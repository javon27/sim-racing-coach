<script lang="ts">
  import {
    installLmuPlugin,
    failureReason,
    type LmuPluginStatus,
    type LmuPluginInstallResult,
  } from "./api";

  let {
    status,
    canDismissForever = false,
    onclose,
    ondismissforever,
    onopensettings,
  }: {
    status: LmuPluginStatus;
    canDismissForever?: boolean;
    onclose: () => void;
    ondismissforever?: () => void;
    onopensettings?: () => void;
  } = $props();

  let installing = $state(false);
  let error: string | null = $state(null);
  let result: LmuPluginInstallResult | null = $state(null);

  const effective = $derived(result ?? status);
  const isDisabledOnly = $derived(effective.state === "disabled");

  function openDialog(el: HTMLDialogElement) {
    if (typeof el.showModal === "function") el.showModal();
    el.setAttribute("open", "");
  }

  async function runInstall() {
    installing = true;
    error = null;
    try {
      result = await installLmuPlugin();
      window.dispatchEvent(new Event("plugin-changed"));
    } catch (e) {
      error = failureReason(e);
    } finally {
      installing = false;
    }
  }
</script>

<dialog use:openDialog aria-label="Install LMU telemetry plugin" oncancel={(e) => { e.preventDefault(); onclose(); }}>
  <h3>LMU telemetry plugin</h3>

  {#if result && result.state === "ready"}
    <p>
      <strong>rFactor2SharedMemoryMapPlugin64.dll</strong> is installed and enabled in
      <code>CustomPluginVariables.JSON</code>.
    </p>
    {#if result.restart_required}
      <p class="warn-note">
        Le Mans Ultimate is currently running — restart LMU so it loads the plugin.
      </p>
    {:else}
      <p>Start Le Mans Ultimate and Nestor will capture your laps automatically.</p>
    {/if}
    {#if !result.vc_runtime_found}
      <p class="hint">
        Note: this plugin needs the Visual C++ 2013 runtime (<code>MSVCR120.dll</code>). If LMU
        still doesn't load it, run the installer in <code>Le Mans Ultimate\Support\Runtimes</code>.
      </p>
    {/if}
    <div class="dialog-actions">
      <button type="button" class="primary" onclick={onclose}>Done</button>
    </div>
  {:else if effective.state === "lmu_not_found"}
    <p>
      Nestor needs the <strong>rF2 Shared Memory Map Plugin</strong> to read live telemetry from
      Le Mans Ultimate, but your LMU folder wasn't auto-detected.
    </p>
    <p class="hint">Set your LMU folder in Settings, then click Install plugin.</p>
    <div class="dialog-actions">
      {#if onopensettings}
        <button type="button" class="primary" onclick={onopensettings}>Open Settings</button>
      {/if}
      <button type="button" onclick={onclose}>Close</button>
    </div>
  {:else if effective.state === "ready"}
    <p>
      The telemetry plugin is installed and enabled in <code>{effective.lmu_dir}</code>.
    </p>
    {#if effective.lmu_running}
      <p class="warn-note">
        If Nestor still shows "No telemetry plugin", restart Le Mans Ultimate so it loads the plugin.
      </p>
    {/if}
    {#if error}
      <p class="err">{error}</p>
    {/if}
    <div class="dialog-actions">
      <button
        type="button"
        onclick={runInstall}
        disabled={installing || !effective.bundled}
      >
        {installing ? "Reinstalling…" : "Reinstall"}
      </button>
      <button type="button" class="primary" onclick={onclose} disabled={installing}>Done</button>
    </div>
  {:else}
    <p>
      {#if isDisabledOnly}
        The <strong>rF2 Shared Memory Map Plugin</strong> is in your LMU folder, but it isn't
        enabled in <code>CustomPluginVariables.JSON</code> yet.
      {:else}
        Nestor needs the <strong>rF2 Shared Memory Map Plugin</strong> to read live telemetry from
        Le Mans Ultimate. Nestor can copy <code>rFactor2SharedMemoryMapPlugin64.dll</code> into
        your LMU <code>Plugins</code> folder and enable it for you.
      {/if}
    </p>
    {#if effective.lmu_dir}
      <p class="hint">LMU folder: <code>{effective.lmu_dir}</code></p>
    {/if}
    {#if effective.lmu_running}
      <p class="warn-note">
        Le Mans Ultimate is running — you'll need to restart LMU after installing.
      </p>
    {/if}
    {#if error}
      <p class="err">{error}</p>
    {/if}
    <div class="dialog-actions">
      <button
        type="button"
        class="primary"
        onclick={runInstall}
        disabled={installing || !effective.bundled}
      >
        {#if installing}
          Installing…
        {:else if isDisabledOnly}
          Enable plugin
        {:else}
          Install plugin
        {/if}
      </button>
      <button type="button" onclick={onclose} disabled={installing}>Not now</button>
      {#if canDismissForever && ondismissforever}
        <button type="button" onclick={ondismissforever} disabled={installing}>
          Don't ask again
        </button>
      {/if}
    </div>
  {/if}
</dialog>

<style>
  dialog {
    max-width: 460px;
    padding: 20px 22px;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: var(--panel);
    color: var(--ink);
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  }
  dialog::backdrop {
    background: rgba(0, 0, 0, 0.55);
  }
  h3 {
    margin: 0 0 10px;
    font-family: var(--display);
    font-size: 16px;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }
  p {
    margin: 0 0 10px;
    font-size: 13px;
    line-height: 1.5;
  }
  code {
    font-family: var(--mono);
    font-size: 12px;
  }
  .hint {
    color: var(--muted);
    font-size: 12px;
  }
  .warn-note {
    color: var(--warn, #b45c09);
    font-size: 12.5px;
  }
  .err {
    color: var(--bad, #e74c3c);
    font-size: 12.5px;
  }
  .dialog-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 14px;
  }
</style>
