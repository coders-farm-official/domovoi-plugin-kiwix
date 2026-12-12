"""What the core's container guard expects of the Kiwix container
(Domovoi SDK 1.5, ``[[containers]]`` id ``server``).

The guard (the core's docs/CONTAINER_GUARD.md) calls :func:`expectation`
once per check: cheap, no docker. It reports the container as the plugin
LAST CREATED it — the name and image on the state row, which reconcile
writes after a successful create — so a settings change is never read as
a swapped image before the watchdog recreates the container. While a
reconcile runs (a new archive recreates the container), until the first
one after a start has finished, or while the settings and the row
disagree, the container is "busy" and the guard waits.

* manage_server off: the household runs kiwix-serve itself; not watched.
* desired_state stopped, or no archives yet (kiwix-serve refuses to
  start with none, so the plugin keeps the container away on purpose):
  stopped; if it runs, it must run the image the plugin created it with.
"""

from __future__ import annotations

from typing import Any

from domovoi.sdk import PluginSDK

from domovoi_plugin_kiwix import names, server

CONTAINER_ID = "server"


async def expectation(sdk: PluginSDK) -> Any:
    from domovoi.sdk import ContainerExpectation  # SDK 1.5

    cfg = sdk.config
    if server.uninstalling():
        # The uninstall hook is removing the container (uninstall.py).
        return ContainerExpectation.unmanaged("Kiwix is being uninstalled")
    if not cfg.manage_server:
        return ContainerExpectation.unmanaged("Kiwix runs elsewhere (manage the server is off)")
    try:
        # This house's name for it (SDK 1.27, names.py).
        wanted_name = names.container_name(str(cfg.container_name))
    except names.NotSettled:
        return ContainerExpectation.unmanaged(
            "the Kiwix server waits until this house's container name is settled")
    if server.refused():
        # Another house's server holds the name: this house expects nothing there.
        return ContainerExpectation.unmanaged(
            "the Kiwix server under this name belongs to another Domovoi house")
    wanted_image = str(cfg.image_tag)
    row = await server.read_row(sdk)
    if row is None or not server.converged_once():
        return ContainerExpectation(
            name=wanted_name, image=wanted_image, busy=True, pulling=wanted_image,
            reason="the Kiwix server is starting with the core",
        )
    name = row.get("container_name") or wanted_name
    if name != wanted_name and names.supported() and not names.owned(name, {}):
        # A bare name this house declined (SDK 1.27, names.py), recorded before
        # its own server was first made: that container is another house's.
        name = wanted_name
    image = row.get("image_tag") or wanted_image
    stopped = row.get("desired_state") == "stopped" or row.get("status") == "no_archives"
    busy = server.reconciling() or (
        not stopped and (name != wanted_name or image != wanted_image)
    )
    return ContainerExpectation(
        name=name,
        image=image,
        state="stopped" if stopped else "running",
        busy=busy,
        reason="the Kiwix container is being created or recreated" if busy else None,
        # The image it is moving to: past 30 minutes the guard keeps
        # waiting while that one is still being pulled.
        pulling=wanted_image if busy else None,
    )
