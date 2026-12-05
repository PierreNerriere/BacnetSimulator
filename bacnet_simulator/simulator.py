"""Coeur du simulateur: application BACnet/IP + boucle d'animation."""

import asyncio
import concurrent.futures
import logging
import time
from functools import partial
from typing import Any, Dict, List, Optional, Tuple, Union

from bacpypes3.apdu import ConfirmedRequestPDU
from bacpypes3.errors import ExecutionError
from bacpypes3.ipv4.app import BBMDApplication, NormalApplication
from bacpypes3.local.device import DeviceObject
from bacpypes3.object import Object
from bacpypes3.pdu import IPv4Address
from bacpypes3.primitivedata import ObjectIdentifier

from .animations import (
    allowed_animations,
    animate,
    animation_kind,
    cast_value,
    validate_animation,
)
from .config import SimulatorConfig
from .network import apply_broadcast_address
from .objects import build_object, is_writable
from .webui import WebUI

_log = logging.getLogger("bacnet_simulator")


class _RequestExpired(Exception):
    """Levee sur une requete confirmee dont la reponse n'est jamais arrivee."""


class _CovSubscriptionCapMixin:
    """Protections contre l'accumulation de souscriptions COV mortes.

    Une souscription avec lifetime=0 est permanente : si l'abonne disparait
    sans se desabonner, bacpypes3 la conserve indefiniment et chaque tick
    d'animation envoie une notification a chaque souscription, vivante ou
    morte. Pire, bacpypes3 n'a aucun timeout sur les requetes confirmees :
    la future d'une notification envoyee a un abonne mort ne se termine
    jamais et la liste interne des requetes en attente croit sans limite,
    ce qui fait saturer le CPU apres quelques heures. On borne donc :
    - le nombre de souscriptions COV (par objet et au total) ;
    - les requetes en attente, expirees apres ``pending_request_timeout`` ;
    - une souscription dont la notification confirmee expire est annulee.
    Le renouvellement d'une souscription existante et l'annulation
    explicite restent toujours acceptes.
    """

    max_cov_subscriptions_per_object = 16
    max_cov_subscriptions_total = 64
    pending_request_timeout = 30.0
    # borne < 256 : au-dela, tous les invoke IDs (mod 256) sont pris et la
    # boucle d'allocation d'invoke ID de bacpypes3 ne termine jamais
    max_pending_requests_per_destination = 64

    async def do_SubscribeCOVRequest(self, apdu) -> None:
        cancel = apdu.issueConfirmedNotifications is None and apdu.lifetime is None
        if not cancel:
            detections = getattr(self, "_cov_detections", {})
            detection = detections.get(apdu.monitoredObjectIdentifier)
            subscriptions = detection.cov_subscriptions if detection else []
            total = sum(len(det.cov_subscriptions) for det in detections.values())
            renewed = any(
                cov.client_addr == apdu.pduSource
                and cov.proc_id == apdu.subscriberProcessIdentifier
                for cov in subscriptions
            )
            if not renewed and (
                len(subscriptions) >= self.max_cov_subscriptions_per_object
                or total >= self.max_cov_subscriptions_total
            ):
                raise ExecutionError(errorClass="resources", errorCode="busy")
        await super().do_SubscribeCOVRequest(apdu)

    def request(self, apdu):  # type: ignore[override]
        future = super().request(apdu)
        if isinstance(apdu, ConfirmedRequestPDU) and not future.done():
            pending = getattr(self, "_pending_requests", None)
            if pending is None:
                pending = self._pending_requests = []
            pending.append((future, asyncio.get_running_loop().time()))
            self._bound_pending_requests(apdu.pduDestination)
        return future

    def _bound_pending_requests(self, destination) -> None:
        """Expire les requetes en attente en trop vers cette destination.

        bacpypes3 n'a pas de timeout : vers un abonne mort, la liste interne
        des requetes en attente croit sans limite et chaque envoi en coute
        O(taille de la liste), ce qui sature le CPU. On la borne ici, dans
        request(), pour que la boucle reste reactive meme en cas de saturation.
        """
        entries = getattr(self, "_requests", {}).get(destination)
        if not entries:
            return
        excess = len(entries) - self.max_pending_requests_per_destination
        if excess > 0:
            for _apdu, oldest in entries[:excess]:
                if not oldest.done():
                    oldest.set_exception(_RequestExpired())

    def cov_notification(self, cov, apdu) -> None:
        future = self.request(apdu)
        if future is not None:
            future.add_done_callback(partial(self._cov_notification_done, cov))

    def _cov_notification_done(self, cov, future) -> None:
        if future.cancelled():
            return
        if not isinstance(future.exception(), _RequestExpired):
            return
        # l'abonne ne repond plus : on abandonne sa souscription si active
        for detection in getattr(self, "_cov_detections", {}).values():
            if cov in detection.cov_subscriptions:
                self.cancel_subscription(cov)
                return

    def expire_stale_requests(self, max_age: float) -> int:
        """Expire les requetes confirmees sans reponse depuis plus de max_age s."""
        pending = getattr(self, "_pending_requests", None)
        if not pending:
            return 0
        now = asyncio.get_running_loop().time()
        expired = 0
        kept = []
        for future, created in pending:
            if future.done():
                continue
            if now - created > max_age:
                future.set_exception(_RequestExpired())
                expired += 1
            else:
                kept.append((future, created))
        self._pending_requests = kept
        return expired


class SimulatorNormalApplication(_CovSubscriptionCapMixin, NormalApplication):
    pass


class SimulatorBBMDApplication(_CovSubscriptionCapMixin, BBMDApplication):
    pass


class BacnetSimulator:
    """Un device BACnet/IP qui heberge des objets animes."""

    def __init__(
        self, config: SimulatorConfig, web_address: Optional[str] = None
    ) -> None:
        self.config = config
        self.app: Optional[Union[NormalApplication, BBMDApplication]] = None
        self.device_object: Optional[DeviceObject] = None
        self.objects: List[Tuple[object, Object]] = []
        self._update_task: Optional[asyncio.Task] = None
        self._maintenance_task: Optional[asyncio.Task] = None
        self._maintenance_interval = 10.0
        self._start_time: float = 0.0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._web_address = web_address
        self._web: Optional[WebUI] = None

    async def start(self) -> None:
        dev = self.config.device
        self.device_object = DeviceObject(
            objectName=dev.name,
            objectIdentifier=ObjectIdentifier(("device", dev.instance)),
            vendorName=dev.vendor_name,
            vendorIdentifier=dev.vendor_identifier,
            modelName=dev.model_name,
            firmwareRevision=dev.firmware_revision,
            applicationSoftwareVersion=dev.software_version,
            maxApduLengthAccepted=1476,
            segmentationSupported="segmentedBoth",
        )
        bind_address = IPv4Address(dev.bind_address)
        if self.config.bbmd.enabled:
            self.app = SimulatorBBMDApplication(self.device_object, bind_address)
            for peer in self.config.bbmd.peers:
                self.app.add_peer(IPv4Address(peer))
        else:
            self.app = SimulatorNormalApplication(self.device_object, bind_address)
        broadcast = apply_broadcast_address(self.app, dev.bind_address, dev.broadcast_address)
        for obj_cfg in self.config.objects:
            obj = build_object(obj_cfg)
            self.app.add_object(obj)
            self.objects.append((obj_cfg, obj))
        self._start_time = time.monotonic()
        self._loop = asyncio.get_running_loop()
        self._update_task = asyncio.create_task(self._update_loop())
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        if self._web_address:
            host, _, port = self._web_address.rpartition(":")
            self._web = WebUI(self, host or "127.0.0.1", int(port))
            self._web.start()
        _log.info(
            "device %s (instance %d) en ecoute sur %s avec %d objet(s)",
            dev.name,
            dev.instance,
            dev.bind_address,
            len(self.objects),
        )
        if broadcast is not None:
            _log.info("adresse de broadcast: %s:%d", broadcast[0], broadcast[1])
        if self.config.bbmd.enabled and isinstance(self.app, BBMDApplication):
            _log.info(
                "mode BBMD actif (Annex J), BDT: %s",
                ", ".join(str(bdte) for bdte in self.app.bbmd.bbmdBDT) or "(vide)",
            )
        for obj_cfg, _ in self.objects:
            _log.info("  - %s:%d (%s)", obj_cfg.type, obj_cfg.instance, obj_cfg.name)

    async def _update_loop(self) -> None:
        interval = self.config.update_interval
        while True:
            self.update_once()
            await asyncio.sleep(interval)

    async def _maintenance_loop(self) -> None:
        """Expire les requetes confirmees sans reponse (abonne COV mort, etc.)."""
        while True:
            await asyncio.sleep(self._maintenance_interval)
            app = self.app
            if app is not None and isinstance(app, _CovSubscriptionCapMixin):
                expired = app.expire_stale_requests(app.pending_request_timeout)
                if expired:
                    _log.info("requetes en attente expirees: %d", expired)

    def update_once(self) -> None:
        """Applique les animations a l'instant courant (utile pour les tests)."""
        t = time.monotonic() - self._start_time
        for obj_cfg, obj in self.objects:
            if obj_cfg.animation is None:
                continue
            kind = animation_kind(obj_cfg.type)
            value = animate(
                obj_cfg.animation,
                kind,
                obj_cfg.value,
                t,
                obj_cfg.number_of_states or 1,
            )
            obj.presentValue = cast_value(kind, value)

    @property
    def web_port(self) -> Optional[int]:
        """Port HTTP reel de l'interface web (None si desactivee)."""
        return self._web.address[1] if self._web is not None else None

    def _describe(self, obj_cfg: Any, obj: Object) -> Dict[str, Any]:
        kind = animation_kind(obj_cfg.type)
        present = obj.presentValue
        if kind == "analog":
            value: Any = float(present)
        elif kind == "binary":
            value = str(present)
        else:
            value = int(present)
        return {
            "id": f"{obj_cfg.type}:{obj_cfg.instance}",
            "type": obj_cfg.type,
            "instance": obj_cfg.instance,
            "name": obj_cfg.name,
            "description": obj_cfg.description,
            "kind": kind,
            "value": value,
            "units": obj_cfg.units,
            "writable": is_writable(obj_cfg.type),
            "animation": (obj_cfg.animation or {}).get("type", "none"),
            "animation_params": obj_cfg.animation,
            "number_of_states": obj_cfg.number_of_states,
            "state_text": obj_cfg.state_text,
        }

    def describe_objects(self) -> List[Dict[str, Any]]:
        """Description JSON de tous les objets et de leur valeur courante."""
        return [self._describe(obj_cfg, obj) for obj_cfg, obj in self.objects]

    def describe(self) -> Dict[str, Any]:
        dev = self.config.device
        return {
            "device": {"name": dev.name, "instance": dev.instance},
            "animations": {
                "analog": list(allowed_animations("analogValue")),
                "binary": list(allowed_animations("binaryValue")),
                "multistate": list(allowed_animations("multiStateValue")),
            },
            "objects": self.describe_objects(),
        }

    def _find_object(self, obj_id: str) -> Tuple[Any, Object, str]:
        obj_type, _, raw_instance = obj_id.partition(":")
        try:
            instance = int(raw_instance)
        except ValueError:
            raise ValueError(
                f"identifiant d'objet invalide: {obj_id!r} (attendu: 'type:instance')"
            )
        for obj_cfg, obj in self.objects:
            if obj_cfg.type == obj_type and obj_cfg.instance == instance:
                return obj_cfg, obj, obj_type
        raise KeyError(obj_id)

    def set_value(self, obj_id: str, value: Any) -> Dict[str, Any]:
        """Modifie la valeur d'un objet (appelable depuis n'importe quel thread)."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if self._loop is not None and running is not self._loop:
            future: concurrent.futures.Future = concurrent.futures.Future()

            def _apply() -> None:
                try:
                    future.set_result(self._set_value_sync(obj_id, value))
                except Exception as exc:
                    future.set_exception(exc)

            self._loop.call_soon_threadsafe(_apply)
            return future.result(timeout=5.0)
        return self._set_value_sync(obj_id, value)

    def set_animation(self, obj_id: str, animation: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Choisit l'animation d'un objet (appelable depuis n'importe quel thread)."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if self._loop is not None and running is not self._loop:
            future: concurrent.futures.Future = concurrent.futures.Future()

            def _apply() -> None:
                try:
                    future.set_result(self._set_animation_sync(obj_id, animation))
                except Exception as exc:
                    future.set_exception(exc)

            self._loop.call_soon_threadsafe(_apply)
            return future.result(timeout=5.0)
        return self._set_animation_sync(obj_id, animation)

    def _set_animation_sync(
        self, obj_id: str, animation: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        obj_cfg, obj, obj_type = self._find_object(obj_id)
        if animation is None:
            animation = {"type": "none"}
        validate_animation(obj_type, animation)
        if str(animation.get("type", "none")) == "none":
            obj_cfg.animation = None
        else:
            obj_cfg.animation = dict(animation)
        return self._describe(obj_cfg, obj)

    def _set_value_sync(self, obj_id: str, value: Any) -> Dict[str, Any]:
        if value is None:
            raise ValueError("'value' est requis")
        obj_cfg, obj, obj_type = self._find_object(obj_id)
        if not is_writable(obj_type):
            raise ValueError(
                f"l'objet {obj_id} n'est pas ecrivable "
                "(seuls les *Value et *Output le sont)"
            )
        kind = animation_kind(obj_type)
        if kind == "multistate":
            states = obj_cfg.number_of_states or 1
            obj.presentValue = max(1, min(states, int(value)))
        else:
            obj.presentValue = cast_value(kind, value)
        obj_cfg.animation = None
        return self._describe(obj_cfg, obj)

    async def stop(self) -> None:
        if self._web is not None:
            await asyncio.to_thread(self._web.stop)
            self._web = None
        if self._update_task is not None:
            self._update_task.cancel()
            try:
                await self._update_task
            except asyncio.CancelledError:
                pass
            self._update_task = None
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
            self._maintenance_task = None
        if self.app is not None:
            self.app.close()
            self.app = None

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()
