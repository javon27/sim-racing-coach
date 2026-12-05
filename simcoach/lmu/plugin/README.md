# Bundled rF2 Shared Memory Map Plugin

`rFactor2SharedMemoryMapPlugin64.dll` is the 64-bit plugin binary from The Iron Wolf's
[rF2SharedMemoryMapPlugin](https://github.com/TheIronWolfModding/rF2SharedMemoryMapPlugin)
(licensed under GNU GPL v3.0 — see `LICENSE` in this directory).

`rFactor2SharedMemoryMapPlugin64.dll` SHA-256: `9d98d77b767812dca5afeb6663f486b3ad5be090c3e10783f36bc73a470ab5e6`.

Nestor never links against or loads this DLL. On user request (startup prompt or
**Settings → Le Mans Ultimate → Install plugin**), Nestor copies it into
`Le Mans Ultimate\Plugins\` and enables it in
`Le Mans Ultimate\UserData\player\CustomPluginVariables.JSON`.
