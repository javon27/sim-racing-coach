<script lang="ts">
  import { onMount, tick } from "svelte";
  import { liveField } from "./live";
  import { eventFeed } from "./events";
  import { getLmuPluginStatus, type LmuPluginStatus } from "./api";
  import { nextTheme, applyTheme, loadTheme, saveTheme, THEME_LABELS, THEME_ICONS, type ThemeMode } from "./theme";
  import SessionBar from "./SessionBar.svelte";
  import PluginSetupDialog from "./PluginSetupDialog.svelte";
  import RaceStrip from "./RaceStrip.svelte";
  import LapList from "./LapList.svelte";
  import ChatPanel from "./ChatPanel.svelte";
  import InputsPanel from "./InputsPanel.svelte";
  import CornerSetupTabs from "./CornerSetupTabs.svelte";
  import TrackMapPane from "./TrackMapPane.svelte";
  import SessionsScreen from "./SessionsScreen.svelte";
  import SettingsScreen from "./SettingsScreen.svelte";
  import TracksScreen from "./TracksScreen.svelte";
  import NestorMark from "./NestorMark.svelte";
  import Splash from "./Splash.svelte";

  type Screen = "coach" | "sessions" | "tracks" | "settings";

  let booted = $state(false);
  let railOpen = $state(false); // narrow-width laps drawer
  let screen: Screen = $state("coach");
  let theme: ThemeMode = $state(loadTheme());
  let selectedLapId: number | undefined = $state(undefined);
  let selectedSessionId: string | undefined = $state(undefined);
  let activeSessionId: string | undefined = $state(undefined);
  // undefined = no session context (ChatPanel shows the latest chat);
  // null = a session was opened that has NO chat (show an empty new chat);
  // string = open that specific chat.
  let activeChatId: string | null | undefined = $state(undefined);

  const PLUGIN_DISMISSED_KEY = "lmuPlugin.dismissed";
  let pluginDialogStatus: LmuPluginStatus | null = $state(null);
  let pluginDialogStartup = $state(false);
  let pluginChecked = false;

  function isPluginDismissed(): boolean {
    try {
      return localStorage.getItem(PLUGIN_DISMISSED_KEY) === "true";
    } catch {
      return false;
    }
  }

  function dismissPluginForever() {
    pluginDialogStatus = null;
    try {
      localStorage.setItem(PLUGIN_DISMISSED_KEY, "true");
    } catch {
      /* storage unavailable */
    }
  }

  async function openPluginDialog() {
    try {
      pluginDialogStatus = await getLmuPluginStatus();
      pluginDialogStartup = false;
    } catch {
      /* server unreachable — SessionBar already shows it */
    }
  }

  $effect(() => {
    if (!booted || pluginChecked) return;
    pluginChecked = true;
    if (isPluginDismissed()) return;
    getLmuPluginStatus()
      .then((st) => {
        if ((st.state === "missing" || st.state === "disabled") && st.bundled) {
          pluginDialogStatus = st;
          pluginDialogStartup = true;
        }
      })
      .catch(() => {
        /* non-fatal: Settings still exposes the plugin installer */
      });
  });

  // Start the shared feeds once, for the whole app lifetime: the /live feed (the
  // Coach rail map's live car + next corner, #151) and the /events feed that
  // replaced the screens' HTTP pollers (#106).
  onMount(() => {
    liveField.start();
    eventFeed.start();
  });

  function toggleTheme() {
    theme = nextTheme(theme);
    applyTheme(theme);
    saveTheme(theme);
  }

  // Draggable divider that grows/shrinks the lap list (its scroll area height).
  let lapsH = $state(280); // px; drives --laps-h on the rail
  let dragStartY = 0;
  let dragStartH = 0;
  let draggingRail = $state(false);
  function railResizeDown(e: PointerEvent) {
    draggingRail = true;
    dragStartY = e.clientY;
    dragStartH = lapsH;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  }
  function railResizeMove(e: PointerEvent) {
    if (!draggingRail) return;
    const max = typeof window !== "undefined" ? window.innerHeight * 0.7 : 700;
    lapsH = Math.max(120, Math.min(dragStartH + (e.clientY - dragStartY), max));
  }
  function railResizeUp() {
    draggingRail = false;
  }

  // #151: the rail map's expand control WIDENS the rail (.main.rail-wide in app.css),
  // pushing the chat column narrower — never over it. Remembered per viewer; a
  // blocked storage just means it isn't remembered. Expanding also gives the map
  // height (widening alone can't grow a height-capped map); collapsing restores it.
  const RAIL_WIDE_KEY = "coachRail.expanded";
  function loadRailWide(): boolean {
    try {
      return localStorage.getItem(RAIL_WIDE_KEY) === "true";
    } catch {
      return false;
    }
  }
  function wideMapH(h: number): number {
    return Math.max(h, Math.round((typeof window !== "undefined" ? window.innerHeight : 800) * 0.5));
  }
  const startWide = loadRailWide();
  let railWide = $state(startWide);
  let mapH = $state(startWide ? wideMapH(200) : 200); // px; drives --map-h on the rail
  let mapHNormal = 200;
  function toggleRailWide() {
    railWide = !railWide;
    if (railWide) {
      mapHNormal = mapH;
      mapH = wideMapH(mapH);
    } else {
      mapH = mapHNormal;
    }
    try {
      localStorage.setItem(RAIL_WIDE_KEY, String(railWide));
    } catch {
      /* private mode / storage disabled — the choice just won't persist */
    }
  }
  // Draggable divider above the track-map pane (mirrors the laps handle). The
  // handle sits above the map, so dragging DOWN shrinks it.
  let mapStartY = 0;
  let mapStartH = 0;
  let draggingMap = $state(false);
  function mapResizeDown(e: PointerEvent) {
    draggingMap = true;
    mapStartY = e.clientY;
    mapStartH = mapH;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  }
  function mapResizeMove(e: PointerEvent) {
    if (!draggingMap) return;
    const max = typeof window !== "undefined" ? window.innerHeight * 0.7 : 700;
    mapH = Math.max(60, Math.min(mapStartH - (e.clientY - mapStartY), max));
  }
  function mapResizeUp() {
    draggingMap = false;
  }

  // A new live session (LapList's onlive): drop the pinned session, lap and map so
  // the rail follows it -- but NOT the chat. A chat spans sessions, tracks and
  // weekends until the driver presses New chat / New session (#167).
  function followLive() {
    selectedLapId = undefined;
    selectedSessionId = undefined;
    activeSessionId = undefined;
    railOpen = false;
  }

  // "New session": clear the selected session, laps, map and chat so the driver
  // starts fresh (back to the live view with an empty chat).
  async function handleNewSession() {
    followLive();
    // Clear-then-set so ChatPanel re-registers an empty chat even if it was
    // already on one (null = fresh empty chat, not "latest").
    activeChatId = undefined;
    await tick();
    activeChatId = null;
  }

  async function handleSelectSession(sessionId: string, chatId?: string) {
    // Clear then re-set so re-selecting the SAME session is a real prop change,
    // which re-arms LapList's review baseline (it may have snapped to live).
    activeSessionId = undefined;
    await tick();
    activeSessionId = sessionId;
    selectedSessionId = sessionId;
    // A lap picked in the previous session must not outrank this one's view (#188).
    selectedLapId = undefined;
    // Open the chat that discussed this session. A session with NO chat resolves
    // to null (empty new chat) — NOT undefined (which would fall back to "latest"
    // and confusingly open an unrelated chat). Clear-then-set so re-selecting the
    // same session still registers as a prop change in ChatPanel.
    activeChatId = undefined;
    await tick();
    activeChatId = chatId ?? null;
    screen = "coach";
  }
</script>

{#if !booted}
  <Splash onready={() => (booted = true)} />
{/if}

{#if booted}
<div class="shell">
  <nav class="nav">
    <div class="logo"><NestorMark size={26} label="Nestor" outline /></div>
    <button
      type="button"
      class="nav-item"
      class:on={screen === "coach"}
      onclick={() => (screen = "coach")}
    >
      <span class="lbl">Coach</span>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.4 8.4 0 0 1-11.9 7.6L4 20.5l1.4-4.9A8.4 8.4 0 1 1 21 11.5z"/></svg>
    </button>
    <button
      type="button"
      class="nav-item"
      class:on={screen === "sessions"}
      onclick={() => (screen = "sessions")}
    >
      <span class="lbl">Sessions</span>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>
    </button>
    <button
      type="button"
      class="nav-item"
      class:on={screen === "tracks"}
      onclick={() => (screen = "tracks")}
    >
      <span class="lbl">Tracks</span>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18l7-4 4 2 7-4V3l-7 4-4-2-7 4z"/><path d="M10 5v12M17 7v12"/></svg>
    </button>
    <div class="sp"></div>
    <button type="button" class="nav-item" onclick={toggleTheme}>
      <span class="lbl">Theme · {THEME_LABELS[theme]}</span>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{@html THEME_ICONS[theme]}</svg>
    </button>
    <button
      type="button"
      class="nav-item"
      class:on={screen === "settings"}
      onclick={() => (screen = "settings")}
    >
      <span class="lbl">Settings</span>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
    </button>
  </nav>
  <div class="content">
    <!-- The Coach screen's header. Sessions/Tracks/Settings have their own. -->
    {#if screen === "coach"}<SessionBar onpluginclick={openPluginDialog} />{/if}
    <div class="screens">
    <section class="screen" class:on={screen === "coach"}>
      <div class="app">
        <div class="main" class:rail-open={railOpen} class:rail-wide={railWide}>
          <!-- Narrow-width only: the rail is hidden by default; this tab slides
               it in as an overlay drawer, dismissed by the scrim. -->
          <button
            type="button"
            class="rail-tab"
            aria-label={railOpen ? "Hide laps panel" : "Show laps panel"}
            aria-expanded={railOpen}
            onclick={() => (railOpen = !railOpen)}
          >{railOpen ? "‹" : "›"}</button>
          {#if railOpen}
            <div class="rail-scrim" role="presentation" onclick={() => (railOpen = false)}></div>
          {/if}
          <aside class="rail" style="--laps-h: {lapsH}px; --map-h: {mapH}px">
            <RaceStrip sessionId={selectedSessionId} />
            <LapList
              sessionId={activeSessionId}
              selectedLapId={selectedLapId ?? null}
              onselect={(detail) => {
                selectedLapId = detail.lap_id;
                selectedSessionId = detail.session_id;
              }}
              onlive={followLive}
            />
            <div
              class="rail-resizer"
              class:dragging={draggingRail}
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize lap list"
              onpointerdown={railResizeDown}
              onpointermove={railResizeMove}
              onpointerup={railResizeUp}
            ></div>
            <CornerSetupTabs lapId={selectedLapId ?? null} sessionId={activeSessionId} />
            <div
              class="rail-resizer"
              class:dragging={draggingMap}
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize track map"
              onpointerdown={mapResizeDown}
              onpointermove={mapResizeMove}
              onpointerup={mapResizeUp}
            ></div>
            <TrackMapPane sessionId={selectedSessionId} expanded={railWide} onexpand={toggleRailWide}
              onpicksession={() => (screen = "sessions")} />
          </aside>
          <div class="coach-main">
            <InputsPanel lapId={selectedLapId ?? null} />
            <ChatPanel
              lapId={selectedLapId}
              sessionId={selectedSessionId}
              chatId={activeChatId}
              onnewsession={handleNewSession}
            />
          </div>
        </div>
      </div>
    </section>
    <section class="screen" class:on={screen === "sessions"}>
      <SessionsScreen onselectSession={handleSelectSession} />
    </section>
    <section class="screen" class:on={screen === "tracks"}>
      {#if screen === "tracks"}<TracksScreen />{/if}
    </section>
    <section class="screen" class:on={screen === "settings"}>
      <SettingsScreen />
    </section>
    </div>
  </div>
</div>
{#if pluginDialogStatus}
  <PluginSetupDialog
    status={pluginDialogStatus}
    canDismissForever={pluginDialogStartup}
    onclose={() => (pluginDialogStatus = null)}
    ondismissforever={dismissPluginForever}
    onopensettings={() => {
      pluginDialogStatus = null;
      screen = "settings";
    }}
  />
{/if}
{/if}
