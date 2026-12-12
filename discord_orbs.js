/* Discord Quest Auto-Complete — by JustSEMI — use at your own risk. Ini melanggar Discord ToS. */
(() => {
  "use strict";

  const CONFIG = {
    videoChunkSeconds: 7,        // detik progress per request video (makin besar = makin sedikit request)
    activityIntervalMs: 20_000,  // jeda antar heartbeat PLAY_ACTIVITY
    maxRetries: 3,               // retry request API yang gagal
    retryBaseMs: 1_000,          // backoff: 1s, 2s, 4s, ...
  };

  const SUPPORTED_TASKS = [
    "WATCH_VIDEO",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO_ON_MOBILE",
    "ACHIEVEMENT_IN_ACTIVITY",
  ];

  const TASK_PRIORITY = {
    WATCH_VIDEO: 0,
    WATCH_VIDEO_ON_MOBILE: 0,
    PLAY_ACTIVITY: 1,
    PLAY_ON_DESKTOP: 2,
    STREAM_ON_DESKTOP: 3,
    ACHIEVEMENT_IN_ACTIVITY: 4,
  };

  const state = {
    stopped: false,
    running: false,
    cleanups: [],
  };

  const log = (...args) => console.log("%c[Quests]%c", "color:#5865F2;font-weight:bold", "color:inherit", ...args);
  const warn = (...args) => console.warn("%c[Quests]%c", "color:#FEE75C;font-weight:bold", "color:inherit", ...args);
  const err = (...args) => console.error("%c[Quests]%c", "color:#ED4245;font-weight:bold", "color:inherit", ...args);

  function sleep(ms) {
    return new Promise((resolve) => {
      const end = Date.now() + ms;
      const tick = () => {
        if (state.stopped || Date.now() >= end) return resolve();
        setTimeout(tick, 250);
      };
      tick();
    });
  }

  function registerCleanup(fn) {
    state.cleanups.push(fn);
    return fn;
  }

  function runCleanups() {
    for (const fn of state.cleanups.splice(0).reverse()) {
      try { fn(); } catch { /* abaikan cleanup yang gagal */ }
    }
  }

  // Stub dulu supaya TUI tidak crash sebelum store siap.
  window.__discordQuestAuto = {
    stop() {
      state.stopped = true;
      log("Stop diminta. Menunggu loop sekarang selesai, lalu patch dikembalikan...");
      runCleanups();
    },
    scan() {
      return state.scan ?? null;
    },
    start() {
      state.error = "Store belum siap. Tunggu inject selesai.";
      return false;
    },
    get status() {
      return {
        running: state.running,
        stopped: state.stopped,
        current: state.current ?? null,
        results: state.results ?? [],
        queue: state.queue ?? [],
        scan: state.scan ?? null,
        done: state.done ?? false,
        error: state.error ?? null,
      };
    },
  };

  if (state.running) {
    warn("Script sudah jalan. Stop dulu: __discordQuestAuto.stop()");
    return;
  }

  let wpRequire;
  try {
    try { delete window.$; } catch { /* tidak wajib */ }
    wpRequire = webpackChunkdiscord_app.push([[Symbol()], {}, (r) => r]);
    webpackChunkdiscord_app.pop();
  } catch {
    err("webpackChunkdiscord_app tidak ditemukan. Jalankan script ini di tab Discord (discord.com/app / desktop app), bukan tab lain.");
    return;
  }

  function findStore(exportKey, predicate, label) {
    let mod = null;
    try {
      mod = Object.values(wpRequire.c).find((x) => {
        try { return predicate(x); } catch { return false; }
      });
    } catch { /* lanjut ke error di bawah */ }

    const store = mod?.exports?.[exportKey];
    if (!store) {
      err(`Store tidak ditemukan: ${label}. Discord kemungkinan baru update struktur internalnya.`);
      throw new Error(`Missing store: ${label}`);
    }
    return store;
  }

  let ApplicationStreamingStore, RunningGameStore, QuestsStore;
  let ChannelStore, GuildChannelStore, FluxDispatcher, api;

  try {
    ApplicationStreamingStore = findStore("A", (x) => x?.exports?.A?.__proto__?.getStreamerActiveStreamMetadata, "ApplicationStreamingStore");
    RunningGameStore = findStore("Ay", (x) => x?.exports?.Ay?.getRunningGames, "RunningGameStore");
    QuestsStore = findStore("A", (x) => x?.exports?.A?.__proto__?.getQuest, "QuestsStore");
    ChannelStore = findStore("A", (x) => x?.exports?.A?.__proto__?.getAllThreadsForParent, "ChannelStore");
    GuildChannelStore = findStore("A", (x) => x?.exports?.A?.__proto__?.getSFWDefaultChannel, "GuildChannelStore");
    FluxDispatcher = findStore("h", (x) => x?.exports?.h?.__proto__?.flushWaitQueue, "FluxDispatcher");
    api = findStore("Bo", (x) => x?.exports?.Bo?.get, "api");
  } catch {
    return; // pesan error sudah dicetak findStore
  }

  const isApp = typeof DiscordNative !== "undefined";

  function normalizeTasks(quest) {
    const taskConfig = quest.config.taskConfig ?? quest.config.taskConfigV2 ?? {};
    const raw = taskConfig.tasks ?? {};

    if (Array.isArray(raw)) {
      const out = {};
      for (const t of raw) {
        const name = t?.type ?? t?.taskType ?? t?.name;
        if (name) out[name] = t;
      }
      return out;
    }
    return raw;
  }

  function getQuestList() {
    const all = allStoreQuests();
    return all
      .filter((quest) => {
        if (!quest?.userStatus?.enrolledAt || quest.userStatus?.completedAt) return false;
        if (new Date(quest.config.expiresAt).getTime() <= Date.now()) return false;
        const tasks = normalizeTasks(quest);
        return SUPPORTED_TASKS.some((t) => tasks[t] != null);
      })
      .sort((a, b) => {
        const ta = SUPPORTED_TASKS.find((t) => normalizeTasks(a)[t] != null);
        const tb = SUPPORTED_TASKS.find((t) => normalizeTasks(b)[t] != null);
        return (TASK_PRIORITY[ta] ?? 99) - (TASK_PRIORITY[tb] ?? 99);
      });
  }

  function getTaskInfo(quest) {
    const tasks = normalizeTasks(quest);
    const taskName = SUPPORTED_TASKS.find((t) => tasks[t] != null);
    const taskData = tasks[taskName] ?? {};
    return {
      taskName,
      taskData,
      applicationId:
        quest.config.application?.id ??
        taskData.applications?.[0]?.id ??
        taskData.applicationId ??
        null,
      secondsNeeded: taskData.target ?? taskData.threshold ?? 0,
      secondsDone: quest.userStatus?.progress?.[taskName]?.value ?? 0,
      questName: quest.config.messages?.questName ?? "(tanpa nama)",
    };
  }

  // Orb = rewards type 4 (orbQuantity); quest non-orb -> 0.
  function getOrbReward(quest) {
    const rewards =
      quest.config?.rewardsConfig?.rewards ??
      quest.config?.rewards ??
      [];
    if (!Array.isArray(rewards)) return 0;
    let total = 0;
    for (const r of rewards) {
      if (!r) continue;
      if (r.type != null && Number(r.type) !== 4) continue;
      const amt = r.orbQuantity ?? r.orb_quantity ?? r.orbs ?? 0;
      if (typeof amt === "number" && Number.isFinite(amt) && amt > 0) total += amt;
    }
    return total;
  }

  // Scan TUI: enrolled bukan syarat, auto-enroll di start().
  function allStoreQuests() {
    const out = new Map();
    for (const q of (QuestsStore.quests?.values() ?? [])) out.set(String(q.id), q);
    for (const key of ["previewQuests", "placementQuests", "sponsoredQuests", "questHomeQuests"]) {
      const src = QuestsStore[key];
      if (!src) continue;
      const vals = src instanceof Map ? [...src.values()] : Array.isArray(src) ? src : Object.values(src ?? {});
      for (const q of vals) {
        if (q?.id && !out.has(String(q.id))) out.set(String(q.id), q);
      }
    }
    return [...out.values()];
  }

  function buildScan() {
    const all = allStoreQuests();
    const items = [];
    for (const quest of all) {
      if (quest.userStatus?.completedAt) continue;
      if (new Date(quest.config.expiresAt).getTime() <= Date.now()) continue;
      const tasks = normalizeTasks(quest);
      const taskName = SUPPORTED_TASKS.find((t) => tasks[t] != null);
      if (!taskName) continue;
      const info = getTaskInfo(quest);
      items.push({
        id: String(quest.id),
        questName: info.questName,
        taskName,
        orbs: getOrbReward(quest),
        secondsNeeded: info.secondsNeeded,
        secondsDone: Math.floor(info.secondsDone),
        expiresAt: quest.config.expiresAt ?? null,
        enrolled: !!quest.userStatus?.enrolledAt,
      });
    }
    items.sort((a, b) => {
      if (b.orbs !== a.orbs) return b.orbs - a.orbs;
      return (TASK_PRIORITY[a.taskName] ?? 99) - (TASK_PRIORITY[b.taskName] ?? 99);
    });
    return { at: new Date().toISOString(), total: items.length, items };
  }

  function getProgressFromHeartbeat(data, quest, taskName) {
    if (!data?.userStatus) return null;
    if (quest.config.configVersion === 1) {
      return data.userStatus.streamProgressSeconds ?? data.userStatus.progress?.[taskName]?.value ?? null;
    }
    return data.userStatus.progress?.[taskName]?.value ?? null;
  }

  function isForeignHeartbeat(data, quest) {
    const questId = data?.quest?.id ?? data?.questId;
    return questId != null && questId !== quest.id;
  }

  async function apiWithRetry(fn, label) {
    let lastErr;
    for (let attempt = 1; attempt <= CONFIG.maxRetries; attempt++) {
      if (state.stopped) throw new Error("stopped");
      try {
        return await fn();
      } catch (e) {
        lastErr = e;
        const status = e?.status ?? e?.response?.status ?? e?.body?.code;
        const fatal = status === 401 || status === 403 || status === 404;
        if (fatal || attempt === CONFIG.maxRetries) break;
        const wait = CONFIG.retryBaseMs * 2 ** (attempt - 1);
        warn(`${label} gagal (attempt ${attempt}/${CONFIG.maxRetries}), retry dalam ${wait}ms...`, e?.message ?? e);
        await sleep(wait);
      }
    }
    throw lastErr ?? new Error(`${label} gagal`);
  }

  function findVocalChannelId() {
    try {
      const dmId = ChannelStore.getSortedPrivateChannels?.()?.[0]?.id;
      if (dmId) return dmId;
    } catch { /* lanjut ke guild */ }

    try {
      const guilds = Object.values(GuildChannelStore.getAllGuilds?.() ?? {});
      for (const guild of guilds) {
        const vocal = guild?.VOCAL;
        if (Array.isArray(vocal) && vocal.length > 0) {
          return vocal[0].channel?.id ?? vocal[0].id ?? null;
        }
      }
    } catch { /* tidak ada */ }
    return null;
  }

  async function runVideoQuest(quest, info) {
    const { questName, secondsNeeded } = info;
    let secondsDone = info.secondsDone;
    let completed = false;

    log(`Spoofing video untuk "${questName}" (${Math.ceil(secondsDone)}s / ${secondsNeeded}s).`);
    console.log(`%c[Quests]%c Jangan tutup tab ini sampai selesai.`, "color:#5865F2;font-weight:bold", "color:inherit");

    while (!state.stopped && secondsDone < secondsNeeded) {
      const chunk = Math.min(CONFIG.videoChunkSeconds, secondsNeeded - secondsDone);
      await sleep(chunk * 1000);
      if (state.stopped) break;

      const timestamp = Math.min(secondsNeeded, secondsDone + chunk + Math.random());
      const res = await apiWithRetry(
        () => api.post({ url: `/quests/${quest.id}/video-progress`, body: { timestamp } }),
        "video-progress"
      );

      completed = res?.body?.completed_at != null;
      secondsDone = Math.min(secondsNeeded, timestamp);
      log(`Video progress: ${Math.floor(secondsDone)}/${secondsNeeded}`); if (state.current) { state.current.value = Math.floor(secondsDone); state.current.target = secondsNeeded; }

      if (completed) break;
    }

    if (!completed && !state.stopped && secondsDone >= secondsNeeded) {
      await apiWithRetry(
        () => api.post({ url: `/quests/${quest.id}/video-progress`, body: { timestamp: secondsNeeded } }),
        "video-progress (final)"
      );
    }

    return state.stopped ? "skipped" : "completed";
  }

  function runPlayOnDesktop(quest, info) {
    if (!isApp) {
      warn(`"${info.questName}" butuh desktop app, bukan browser. Dilewati.`);
      return Promise.resolve("skipped");
    }
    if (!info.applicationId) {
      warn(`"${info.questName}": applicationId tidak ditemukan. Dilewati.`);
      return Promise.resolve("skipped");
    }

    return (async () => {
      const res = await apiWithRetry(
        () => api.get({ url: `/applications/public?application_ids=${info.applicationId}` }),
        "get application"
      );
      const appData = res?.body?.[0];
      if (!appData) {
        warn(`"${info.questName}": data aplikasi kosong. Dilewati.`);
        return "skipped";
      }

      const pid = Math.floor(Math.random() * 30000) + 1000;
      const exeName =
        appData.executables?.find((x) => x.os === "win32")?.name?.replace(/>/g, "") ??
        appData.name.replace(/[\/\\:*?"<>|]/g, "");

      const fakeGame = {
        cmdLine: `C:\\Program Files\\${appData.name}\\${exeName}`,
        exeName,
        exePath: `c:/program files/${appData.name.toLowerCase()}/${exeName}`,
        hidden: false,
        isLauncher: false,
        id: info.applicationId,
        name: appData.name,
        pid,
        pidPath: [pid],
        processName: appData.name,
        start: Date.now(),
      };

      let realGames = [];
      try { realGames = RunningGameStore.getRunningGames() ?? []; } catch { /* ignore */ }
      const realGetRunningGames = RunningGameStore.getRunningGames;
      const realGetGameForPID = RunningGameStore.getGameForPID;
      const fakeGames = [fakeGame];

      RunningGameStore.getRunningGames = () => fakeGames;
      RunningGameStore.getGameForPID = (p) => fakeGames.find((x) => x.pid === p);
      FluxDispatcher.dispatch({ type: "RUNNING_GAMES_CHANGE", removed: realGames, added: [fakeGame], games: fakeGames });

      log(`Spoofed game ke "${appData.name}". Tunggu ${Math.ceil((info.secondsNeeded - info.secondsDone) / 60)} menit lagi.`);

      return new Promise((resolve) => {
        let finished = false;

        const cleanup = () => {
          RunningGameStore.getRunningGames = realGetRunningGames;
          RunningGameStore.getGameForPID = realGetGameForPID;
          FluxDispatcher.dispatch({ type: "RUNNING_GAMES_CHANGE", removed: [fakeGame], added: [], games: realGames });
          FluxDispatcher.unsubscribe("QUESTS_SEND_HEARTBEAT_SUCCESS", onHeartbeat);
        };

        const finish = (result) => {
          if (finished) return;
          finished = true;
          cleanup();
          resolve(result);
        };

        registerCleanup(() => finish("skipped"));

        function onHeartbeat(data) {
          if (finished || state.stopped) return finish("skipped");
          if (isForeignHeartbeat(data, quest)) return;
          const progress = getProgressFromHeartbeat(data, quest, "PLAY_ON_DESKTOP");
          if (progress == null) return;
          log(`Quest progress: ${Math.floor(progress)}/${info.secondsNeeded}`); if (state.current) { state.current.value = Math.floor(progress); state.current.target = info.secondsNeeded; }
          if (progress >= info.secondsNeeded) finish("completed");
        }

        FluxDispatcher.subscribe("QUESTS_SEND_HEARTBEAT_SUCCESS", onHeartbeat);
      });
    })();
  }

  function runStreamOnDesktop(quest, info) {
    if (!isApp) {
      warn(`"${info.questName}" butuh desktop app, bukan browser. Dilewati.`);
      return Promise.resolve("skipped");
    }
    if (!info.applicationId) {
      warn(`"${info.questName}": applicationId tidak ditemukan. Dilewati.`);
      return Promise.resolve("skipped");
    }

    const pid = Math.floor(Math.random() * 30000) + 1000;
    const realFunc = ApplicationStreamingStore.getStreamerActiveStreamMetadata;

    ApplicationStreamingStore.getStreamerActiveStreamMetadata = () => ({
      id: info.applicationId,
      pid,
      sourceName: null,
    });

    log(`Spoofed stream ke target game untuk "${info.questName}".`);
    warn("Kamu tetap harus Go Live beneran di VC, minimal 1 orang lain di VC yang sama.");

    return new Promise((resolve) => {
      let finished = false;

      const cleanup = () => {
        ApplicationStreamingStore.getStreamerActiveStreamMetadata = realFunc;
        FluxDispatcher.unsubscribe("QUESTS_SEND_HEARTBEAT_SUCCESS", onHeartbeat);
      };

      const finish = (result) => {
        if (finished) return;
        finished = true;
        cleanup();
        resolve(result);
      };

      registerCleanup(() => finish("skipped"));

      function onHeartbeat(data) {
        if (finished || state.stopped) return finish("skipped");
        if (isForeignHeartbeat(data, quest)) return;
        const progress = getProgressFromHeartbeat(data, quest, "STREAM_ON_DESKTOP");
        if (progress == null) return;
        log(`Quest progress: ${Math.floor(progress)}/${info.secondsNeeded}`); if (state.current) { state.current.value = Math.floor(progress); state.current.target = info.secondsNeeded; }
        if (progress >= info.secondsNeeded) finish("completed");
      }

      FluxDispatcher.subscribe("QUESTS_SEND_HEARTBEAT_SUCCESS", onHeartbeat);
    });
  }

  async function runPlayActivity(quest, info) {
    const channelId = findVocalChannelId();
    if (!channelId) {
      warn(`"${info.questName}": tidak ada voice channel / DM voice yang ditemukan. Dilewati.`);
      return "skipped";
    }

    const streamKey = `call:${channelId}:1`;
    log(`Completing quest "${info.questName}" via PLAY_ACTIVITY (channel ${channelId}).`);

    while (!state.stopped) {
      const res = await apiWithRetry(
        () => api.post({ url: `/quests/${quest.id}/heartbeat`, body: { stream_key: streamKey, terminal: false } }),
        "activity heartbeat"
      );

      const progress = res?.body?.progress?.PLAY_ACTIVITY?.value ?? 0;
      log(`Quest progress: ${progress}/${info.secondsNeeded}`); if (state.current) { state.current.value = progress; state.current.target = info.secondsNeeded; }

      if (progress >= info.secondsNeeded) {
        await apiWithRetry(
          () => api.post({ url: `/quests/${quest.id}/heartbeat`, body: { stream_key: streamKey, terminal: true } }),
          "activity heartbeat (terminal)"
        );
        return "completed";
      }

      await sleep(CONFIG.activityIntervalMs);
    }

    return "skipped";
  }

  // Achievement: heartbeat gagal lanjut OAuth discordsays.
  async function runAchievementBypass(quest, info) {
    const appId = String(info.applicationId || "");
    if (!/^\d+$/.test(appId)) {
      warn(`"${info.questName}": application_id tidak valid untuk achievement.`);
      return "skipped";
    }
    let preIds;
    try {
      const before = await apiWithRetry(() => api.get({ url: "/oauth2/tokens" }), "oauth snapshot");
      const list = Array.isArray(before?.body) ? before.body : [];
      preIds = new Set(list.filter((t) => String(t?.application?.id) === appId).map((t) => String(t.id)));
    } catch (e) {
      warn(`"${info.questName}": snapshot OAuth gagal (${e?.message ?? e}), bypass dibatalkan.`);
      return "skipped";
    }
    let started = false;
    try {
      const q = new URLSearchParams({
        response_type: "code", client_id: appId,
        scope: "identify applications.commands applications.entitlements",
      });
      started = true;
      const authRes = await api.post({
        url: `/oauth2/authorize?${q}`,
        query: { response_type: "code", client_id: appId, scope: "identify applications.commands applications.entitlements" },
        body: { permissions: "0", authorize: true, integration_type: 1, location_context: { guild_id: "10000", channel_id: "10000", channel_type: 10000 } },
      });
      const location = authRes?.body?.location;
      const code = location ? new URL(location).searchParams.get("code") : null;
      if (!code) throw new Error("code OAuth tidak ketemu");
      const ticketRes = await api.post({ url: `/applications/${appId}/proxy-tickets`, body: {} });
      const ticket = ticketRes?.body?.ticket;
      if (!ticket) throw new Error("proxy ticket kosong");
      const referrer = `https://${appId}.discordsays.com/?instance_id=example-cl-instance&platform=desktop&discord_proxy_ticket=${encodeURIComponent(ticket)}`;
      const host = `${appId}.discordsays.com`;
      const ds = async (path, headers, body) => {
        const res = await fetch(`https://${host}${path}`, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body: JSON.stringify(body),
        });
        return { ok: res.ok, status: res.status, text: await res.text() };
      };
      const authDs = await ds("/.proxy/acf/authorize",
        { "X-Auth-Token": "", "X-Discord-Quest-ID": String(quest.id), Referer: referrer }, { code });
      let dsToken;
      try { dsToken = JSON.parse(authDs.text).token; } catch { dsToken = null; }
      if (!authDs.ok || !dsToken) throw new Error(`discordsays authorize HTTP ${authDs.status}: ${authDs.text.slice(0, 200)}`);
      const prog = await ds("/.proxy/acf/quest/progress",
        { "X-Auth-Token": dsToken, "X-Discord-Quest-ID": String(quest.id), Referer: referrer },
        { progress: info.secondsNeeded, quest_id: String(quest.id) });
      if (!prog.ok) throw new Error(`discordsays progress HTTP ${prog.status}: ${prog.text.slice(0, 200)}`);
      log(`Achievement bypass selesai untuk "${info.questName}".`);
      return "completed";
    } catch (e) {
      warn(`Achievement bypass "${info.questName}" gagal: ${e?.message ?? e}`);
      return "skipped";
    } finally {
      if (started) {
        try {
          const after = await api.get({ url: "/oauth2/tokens" });
          const list = Array.isArray(after?.body) ? after.body : [];
          for (const g of list) {
            const gid = String(g?.id || "");
            if (gid && !preIds.has(gid) && String(g?.application?.id) === appId) {
              try { await api.del({ url: `/oauth2/tokens/${gid}` }); } catch { /* abaikan */ }
            }
          }
        } catch { /* cleanup gagal tidak masalah */ }
      }
    }
  }

  async function runAchievement(quest, info) {
    const channelId = findVocalChannelId();
    if (channelId && info.applicationId) {
      const key = `call:${channelId}:1`;
      const beat = { stream_key: key, application_id: String(info.applicationId), terminal: false };
      let fails = 0;
      while (!state.stopped && fails < 3) {
        try {
          const res = await apiWithRetry(
            () => api.post({ url: `/quests/${quest.id}/heartbeat`, body: beat }),
            "achievement heartbeat"
          );
          const progress = res?.body?.progress?.ACHIEVEMENT_IN_ACTIVITY?.value ?? info.secondsDone;
          log(`Quest progress: ${progress}/${info.secondsNeeded}`); if (state.current) { state.current.value = progress; state.current.target = info.secondsNeeded; }
          if (progress >= info.secondsNeeded) {
            try {
              await api.post({ url: `/quests/${quest.id}/heartbeat`, body: { ...beat, terminal: true } });
            } catch { /* abaikan */ }
            return "completed";
          }
          fails = 0;
        } catch (e) {
          if ([400, 401, 403, 404, 409, 410].includes(e?.status)) break;
          fails++;
        }
        if (state.stopped) return "skipped";
        await sleep(CONFIG.activityIntervalMs);
      }
    }
    if (state.stopped) return "skipped";
    warn(`Heartbeat achievement "${info.questName}" tidak diterima, coba Discord Says bypass...`);
    return runAchievementBypass(quest, info);
  }

  async function runQuest(quest) {
    const info = getTaskInfo(quest);
    if (!info.taskName || !info.secondsNeeded) {
      warn(`Quest "${info.questName}" tidak punya task/target yang valid. Dilewati.`);
      return "skipped";
    }

    log(`\n— "${info.questName}" [${info.taskName}] perlu ${info.secondsNeeded}s, sudah ${Math.floor(info.secondsDone)}s —`);

    switch (info.taskName) {
      case "WATCH_VIDEO":
      case "WATCH_VIDEO_ON_MOBILE":
        return runVideoQuest(quest, info);
      case "PLAY_ON_DESKTOP":
        return runPlayOnDesktop(quest, info);
      case "STREAM_ON_DESKTOP":
        return runStreamOnDesktop(quest, info);
      case "PLAY_ACTIVITY":
        return runPlayActivity(quest, info);
      case "ACHIEVEMENT_IN_ACTIVITY":
        return runAchievement(quest, info);
      default:
        warn(`Task "${info.taskName}" tidak didukung. Dilewati.`);
        return "skipped";
    }
  }

  // MAIN: scan, acc, start urut orb terbanyak.
  function initStateForRun() {
    state.running = true;
    state.stopped = false;
    state.cleanups = [];
    state.current = null;
    state.results = [];
    state.done = false;
    state.error = null;
  }

  // Auto-accept: POST enroll; response snake_case dinormalisasi ke camelCase.
  function normalizeUserStatus(body, fallback) {
    if (!body || typeof body !== "object") return fallback ?? null;
    const out = { ...body };
    out.enrolledAt = body.enrolledAt ?? body.enrolled_at ?? fallback?.enrolledAt ?? null;
    out.completedAt = body.completedAt ?? body.completed_at ?? fallback?.completedAt ?? null;
    out.claimedAt = body.claimedAt ?? body.claimed_at ?? fallback?.claimedAt ?? null;
    return out;
  }

  async function ensureEnrolled(quest) {
    if (quest.userStatus?.enrolledAt) return quest.userStatus;
    try {
      const res = await apiWithRetry(
        () => api.post({ url: `/quests/${quest.id}/enroll`, body: { location: 0 } }),
        "enroll"
      );
      if (res?.body && typeof res.body === "object") {
        const status = normalizeUserStatus(res.body, quest.userStatus);
        quest.userStatus = status;
        return status;
      }
      return quest.userStatus ?? null;
    } catch (e) {
      warn(`Enroll "${quest.config.messages?.questName ?? quest.id}" gagal: ${e?.message ?? e}`);
      return null;
    }
  }

  // Claim butuh body persis client asli; captcha dari server tidak bisa di-bypass pure API.
  function sealedFor(questId) {
    try {
      const q = QuestsStore.getQuest?.(questId);
      return q?.trafficMetadataSealed ?? q?.traffic_metadata_sealed ?? null;
    } catch {
      return null;
    }
  }

  async function claimReward(quest) {
    if (quest.userStatus?.claimedAt) return true;
    const questName = quest.config.messages?.questName ?? quest.id;
    const body = {
      platform: 0,
      location: 11,
      is_targeted: false,
      metadata_sealed: null,
      traffic_metadata_sealed: sealedFor(quest.id),
    };
    try {
      const res = await api.post({ url: `/quests/${quest.id}/claim-reward`, body });
      const payload = res?.body ?? {};
      const claimedAt = payload.claimed_at ?? payload.claimedAt ?? payload.user_status?.claimed_at ?? payload.user_status?.claimedAt ?? null;
      if (!claimedAt) {
        if (payload.captcha_key || payload.captcha_sitekey) {
          warn(`Claim "${questName}" kena captcha. Buka halaman Quests di Discord lalu klik Claim manual 1x, reward langsung masuk.`);
        } else {
          warn(`Claim "${questName}" belum terkonfirmasi (claimed_at kosong). Claim manual di halaman Quests.`);
        }
        return false;
      }
      quest.userStatus = normalizeUserStatus({ ...(quest.userStatus ?? {}), claimed_at: claimedAt }, quest.userStatus);
      try {
        FluxDispatcher.dispatch({
          type: "QUESTS_CLAIM_REWARD_SUCCESS",
          questId: quest.id,
          entitlements: {
            claimedAt,
            items: Array.isArray(payload.entitlements) ? payload.entitlements : Array.isArray(payload.items) ? payload.items : [],
            errors: [],
          },
        });
      } catch { /* dispatch gagal tidak masalah, claim di server sudah masuk */ }
      log(`Claimed reward "${questName}".`);
      return true;
    } catch (e) {
      const payload = e?.body ?? {};
      if (e?.status === 400 && (payload.captcha_key || payload.captcha_sitekey)) {
        warn(`Claim "${questName}" kena captcha. Buka halaman Quests di Discord lalu klik Claim manual 1x, reward langsung masuk.`);
        return false;
      }
      warn(`Claim "${questName}" gagal: ${e?.message ?? e}`);
      return false;
    }
  }

  async function runSelected(selectedIds) {
    const scan = state.scan ?? buildScan();
    const byId = new Map((scan.items ?? []).map((i) => [String(i.id), i]));
    let ordered;
    if (Array.isArray(selectedIds) && selectedIds.length > 0) {
      const picked = selectedIds.map((id) => byId.get(String(id))).filter(Boolean);
      picked.sort((a, b) => (b.orbs - a.orbs) || ((TASK_PRIORITY[a.taskName] ?? 99) - (TASK_PRIORITY[b.taskName] ?? 99)));
      ordered = picked;
    } else {
      ordered = [...(scan.items ?? [])];
    }

    state.queue = ordered.map((i) => ({ id: i.id, questName: i.questName, taskName: i.taskName, orbs: i.orbs }));

    if (ordered.length === 0) {
      log("Tidak ada quest aktif yang belum selesai.");
      state.running = false;
      state.done = true;
      state.current = null;
      return;
    }

    const allQuests = allStoreQuests();
    const byQuestId = new Map(allQuests.map((q) => [String(q.id), q]));
    const quests = ordered.map((i) => byQuestId.get(String(i.id))).filter(Boolean);

    log(`Menjalankan ${quests.length} quest. Urutan: orb terbanyak dulu.`);
    log(`Stop kapan saja dengan: __discordQuestAuto.stop()`);

    const results = state.results;

    try {
      for (const quest of quests) {
        if (state.stopped) break;
        const enrolledStatus = await ensureEnrolled(quest);
        if (!enrolledStatus?.enrolledAt && !quest.userStatus?.enrolledAt) {
          const failedInfo = getTaskInfo(quest);
          warn(`Quest "${failedInfo.questName}" belum ke-accept, dilewati. Klik Accept Quest manual di Discord lalu coba lagi.`);
          results.push({ quest: failedInfo.questName, task: failedInfo.taskName, orbs: getOrbReward(quest), result: "skipped" });
          continue;
        }
        const info = getTaskInfo(quest);
        state.current = { quest: info.questName, task: info.taskName, orbs: getOrbReward(quest), value: Math.floor(info.secondsDone), target: info.secondsNeeded };

        try {
          const result = await runQuest(quest);
          let claimed = false;
          if (result === "completed" && !state.stopped) {
            claimed = await claimReward(quest);
          }
          results.push({ quest: info.questName, task: info.taskName, orbs: getOrbReward(quest), result, claimed });
          if (result === "completed") log(`Quest selesai: "${info.questName}"${claimed ? " (claimed)" : ""}`);
          else warn(`Quest dilewati: "${info.questName}"`);
        } catch (e) {
          err(`Quest gagal: "${info.questName}" —`, e?.message ?? e);
          results.push({ quest: info.questName, task: info.taskName, orbs: getOrbReward(quest), result: "failed" });
          state.error = String(e?.message ?? e);
          runCleanups();
          if (state.stopped) break;
        } finally {
          state.current = null;
        }
      }
    } finally {
      runCleanups();
      state.running = false;
      state.done = true;
      state.current = null;
    }

    console.table(results);
    const done = results.filter((r) => r.result === "completed").length;
    const skipped = results.filter((r) => r.result === "skipped").length;
    const failed = results.filter((r) => r.result === "failed").length;
    const claimedN = results.filter((r) => r.claimed).length;
    const orbsEarned = results.filter((r) => r.result === "completed" && r.claimed).reduce((s, r) => s + (r.orbs ?? 0), 0);
    log(`Ringkasan: ${done} selesai, ${skipped} dilewati, ${failed} gagal, ${claimedN} claimed. Orb claimed: ${orbsEarned}.${state.stopped ? " (dihentikan manual)" : ""}`);
  }

  window.__discordQuestAuto.scan = () => {
    try {
      state.scan = buildScan();
      return state.scan;
    } catch (e) {
      state.error = String(e?.message ?? e);
      return null;
    }
  };
  window.__discordQuestAuto.start = (ids) => {
    if (state.running) {
      warn("Masih ada run yang jalan. Stop dulu: __discordQuestAuto.stop()");
      return false;
    }
    initStateForRun();
    if (!state.scan) {
      try { state.scan = buildScan(); } catch { /* runSelected akan handle */ }
    }
    runSelected(ids).catch((e) => {
      err("Error tak terduga:", e);
      state.error = String(e?.message ?? e);
      state.done = true;
      runCleanups();
      state.running = false;
    });
    return true;
  };

  // Via TUI cuma scan; paste manual langsung jalan.
  try { state.scan = buildScan(); } catch (e) { state.error = String(e?.message ?? e); }
  const _fromTui = window.__discordQuestAutoArm === true;
  if (_fromTui) {
    delete window.__discordQuestAutoArm;
    log(`Scan selesai: ${state.scan?.total ?? 0} quest available. Menunggu acc dari TUI...`);
  } else {
    window.__discordQuestAuto.start();
  }
})();
