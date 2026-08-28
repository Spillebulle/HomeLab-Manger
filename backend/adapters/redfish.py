"""
Generic Redfish adapter - supports:
  HP iLO 5+ (full Redfish 1.6+)
  Dell iDRAC 8+ (Redfish 1.0+)
  Huawei iBMC (Redfish 1.0+)

For HP iLO 4 only the /status key works (no full Redfish on that version).
"""
import asyncio
import logging
import re
import time
from typing import Any
import httpx
from .base import BaseAdapter, read_until_prompt

logger = logging.getLogger(__name__)


# pysnmp 7.x leaks when SnmpEngine() is built repeatedly - and the Huawei
# enrichment path used to build ~4 per poll cycle, per iBMC device (one each in
# _huawei_enrich / _huawei_enrich_power / _huawei_pcie_cards /
# _huawei_chassis_model). Each engine drags in a large MIB/config datastore that
# close_dispatcher() doesn't fully reclaim, AND leaves a UDP transport registered
# on the event loop that the loop keeps servicing forever. The observed symptom
# was a container creeping to multi-GB RAM and one core pinned at 100%, getting
# "slower and slower" as orphaned transports accumulated. Fix: build exactly one
# engine/USM/transport per (host, port, USM identity) and reuse it for the life
# of the process - never close the dispatcher. The poller and every HTTP handler
# share uvicorn's single event loop, so a cached transport stays bound to a live
# loop. Keyed including the secrets so a credential change rebuilds cleanly (the
# stale engine leaks once, which is acceptable for a rare event).
_SNMP_SETUP_CACHE: dict[tuple, tuple] = {}


def _to_float(v) -> float | None:
    """Coerce a Redfish numeric that may arrive as a JSON string ("33.0") to
    float; None/empty/non-numeric → None."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ── iBMC CLI text helpers ─────────────────────────────────────────────────────
# Huawei's iBMC has no Redfish thermal-control action on the V3 generation, so
# fan mode and duty are only reachable through the `ipmcget` / `ipmcset`
# commands in its SSH shell. That shell is a restricted CLI - a verb plus
# flags, never a pipeline - and everything below works on its text.
#
# Verified against a 5288 V3. The output is prose, not a `Label : value`
# table, and the three commands each answer in a different shape:
#
#     ipmcget -d faninfo      Current mode: auto
#                             Current mode: manual,timeout 888 seconds.
#                             Manual fan level is 30.
#
#     ipmcset -d fanmode      Set fan mode successfully.
#                             Current Mode:       manual
#                             Time out    :       4294967295 seconds
#
#     ipmcset -d fanlevel     Set fan level successfully.
#                             Current Mode:        manual, timeout 261 seconds.
#                             Manual Fan Level:    40%
#
# So each field is pulled by regex from the whole capture. `[^\d\r\n]*` is the
# load-bearing part: it stops a pattern at the end of its line so it cannot
# reach into the next line's number. Without it the level pattern matches
# "Set fan level successfully." and then swallows the timeout from the line
# below, reporting a 261% fan.
_FAN_MODE_RE    = re.compile(r"\b(manual|auto)\b", re.I)
_FAN_TIMEOUT_RE = re.compile(r"time\s*out[^\d\r\n]*(\d+)", re.I)
_FAN_LEVEL_RE   = re.compile(r"fan\s+level[^\d\r\n]*(\d+)", re.I)


def _ibmc_set_failed(output: str) -> str | None:
    """Return the reason an `ipmcset` did not take, or None if it did.

    Success is stated ("Set fan mode successfully."); failure is not. The
    firmware answers a bad command with prose that shares no common prefix -
    "Too many parameters.", "Input parameter[-d] error" - and still exits 0, so
    matching on the *success* wording is the only reliable test. An empty
    capture is read as success: some setters print nothing, and there is no
    evidence either way to report."""
    text = (output or "").strip()
    if not text or re.search(r"success", text, re.I):
        return None
    return text.split("\n")[0].strip()


# The iBMC shell prompt, e.g. `iBMC:/->`. Anchored at the end of the capture it
# says "the command is finished"; unanchored it identifies a prompt to strip out
# of a line. Specific enough (name, colon, path, arrow) that a line of output
# will not be mistaken for one.
_IBMC_PROMPT_END_RE = re.compile(r"[\w.\-]*:[^\s]*->\s*$")
_IBMC_PROMPT_ANY_RE = re.compile(r"[\w.\-]*:[^\s]*->")


def _strip_cli_noise(raw: str, command: str) -> str:
    """Drop the echoed command and every prompt from a shell capture, so the
    console shows the output and nothing else.

    Line endings are normalised first, and bare CR counts as a break: a PTY
    capture from this firmware can arrive CRLF, LF or CR-only, and stripping CR
    the way the D-Link path does would fuse a CR-only capture into one line -
    which defeats the end-of-line guards in the parsers above.

    Prompts are removed wherever they appear, not just on the last line: the
    echo often arrives glued to the prompt that preceded it
    (`iBMC:/->ipmcget -d faninfo`), and a capture can carry more than one."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    cmd = command.strip()
    kept: list[str] = []
    for line in text.split("\n"):
        bare = _IBMC_PROMPT_ANY_RE.sub("", line).strip()
        if cmd and bare == cmd:
            continue                                        # the echoed command
        if not bare and _IBMC_PROMPT_ANY_RE.search(line):
            continue                                        # a bare prompt
        kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def _parse_faninfo(text: str) -> dict:
    """Pull mode / duty / remaining timeout out of any of the three shapes
    above. In auto mode the firmware prints the mode alone, so level and
    timeout are absent rather than zero."""
    body = text or ""
    m_mode    = _FAN_MODE_RE.search(body)
    m_timeout = _FAN_TIMEOUT_RE.search(body)
    m_level   = _FAN_LEVEL_RE.search(body)
    mode = m_mode.group(1).lower() if m_mode else None
    return {
        "mode":       mode,
        "modeRaw":    m_mode.group(1) if m_mode else None,
        "level":      int(m_level.group(1)) if m_level else None,
        "timeoutSec": int(m_timeout.group(1)) if m_timeout else None,
    }


# A long log (`ipmcget -d sel`) can stop at a pager rather than the prompt,
# which reads as a truncated capture. Feed it spaces, bounded.
_IBMC_PAGER_RE = re.compile(r"(--\s*more\s*--|press\s+any\s+key|\(q\s+to\s+quit\))", re.I)
_IBMC_PAGER_MAX = 40


def _parse_ledinfo(text: str) -> list[dict]:
    """Parse `ipmcget -d ledinfo` - here the output really is a `Label : value`
    table, in blocks that each start with `LED Name`:

        LED Name               : UIDLed
        LED Mode               : Local Control
        LED State              : OFF
        LED Color              : BLUE

    Only the four fields worth showing are kept; the colour capabilities and
    the per-mode defaults are noise for our purposes."""
    leds: list[dict] = []
    cur: dict | None = None
    for line in (text or "").split("\n"):
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "led name":
            cur = {"name": v}
            leds.append(cur)
        elif cur is not None:
            if   k == "led state": cur["state"] = v
            elif k == "led mode":  cur["mode"]  = v
            elif k == "led color": cur["color"] = v
    return leds


def _uid_led(leds: list[dict]) -> dict | None:
    """The identify LED out of a ledinfo capture. Matched on the name
    containing "uid" rather than on an exact `UIDLed`, since the other block on
    this firmware is `SysHealLed` and there is no reason to bet on the casing."""
    for led in leds:
        if "uid" in (led.get("name") or "").lower():
            return led
    return None


# `ipmcget -d bootdevice` answers with one line: "Boot device:    Unspecified".
_BOOT_DEVICE_RE = re.compile(r"boot\s*device\s*:\s*(.+)", re.I)


def _parse_bootdevice(text: str) -> str | None:
    m = _BOOT_DEVICE_RE.search(text or "")
    return m.group(1).strip() if m else None




# `ipmcget -d shutdowntimeout` answers with the state, and (when enabled) the
# value on a second line:
#
#     Graceful shutdown timeout state :    disabled
#
# Only the disabled form has been seen, so the value is read defensively: the
# first number on any line that is not the state line. "disabled" does not
# contain the word "enabled", so the word-boundary test is safe on both.
def _parse_shutdown_timeout(text: str) -> dict:
    body = text or ""
    enabled = bool(re.search(r"\benabled\b", body, re.I))
    seconds = None
    for line in body.split("\n"):
        if "state" in line.lower():
            continue
        m = re.search(r"(\d+)", line)
        if m:
            seconds = int(m.group(1))
            break
    return {"enabled": enabled, "seconds": seconds}




# ── iBMC RAID CLI ─────────────────────────────────────────────────────────────
# `ipmcget -d raid -v all` and `ipmcget -d pdinfo -v <controller> all`. Both are
# blocks of `Label : value` separated by dashed rules, and both bury something
# in an INDENTED sub-block that a naive line parser would flatten into the
# wrong field:
#
#   raid    PHY Status  :                    <- 32 counters of zeros, all indented
#               PHY #0 :
#                   Invalid Dword Count : 0
#
#   pdinfo  Health Status : Abnormal         <- the reason, and the only place it appears
#               Details :
#                   Media Errors
#
# So indentation is significant in both: the RAID parser takes column-0 lines
# only, and the pdinfo parser collects indented lines under `Details` as the
# health reasons.
_RAID_HEADER_RE = re.compile(r"RAID\s+Controller\s+#(\d+)", re.I)
_PD_HEADER_RE   = re.compile(r"^\s*Physical\s+Drive\s+Information", re.I)
_INT_IN_RE      = re.compile(r"-?\d+")


def _cli_int(v: str | None) -> int | None:
    """First integer in a value like `33(Celsius)`, `16764 GB` or `94%`."""
    m = _INT_IN_RE.search(v or "")
    return int(m.group()) if m else None


def _is_rule(line: str) -> bool:
    t = line.strip()
    return bool(t) and set(t) == {"-"}


# Only the fields worth a column. The rest of pdinfo - SAS addresses, hot-spare
# role, patrol-read flag - is noise in a homelab and can be read in the console.
_PD_FIELDS = {
    "id":                     ("id",              _cli_int),
    "device name":            ("name",            str),
    "manufacturer":           ("manufacturer",    str),
    "serial number":          ("serial",          str),
    "model":                  ("model",           str),
    "firmware version":       ("firmware",        str),
    "health status":          ("health",          str),
    "firmware status":        ("firmwareStatus",  str),
    "power state":            ("powerState",      str),
    "media type":             ("mediaType",       str),
    "interface type":         ("interfaceType",   str),
    "link speed":             ("linkSpeed",       str),
    "drive temperature":      ("celsius",         _cli_int),
    "capacity":               ("capacityGB",      _cli_int),
    "remnant media wearout":  ("wearout",         str),
    "rebuild in progress":    ("rebuilding",      str),
    "media error count":      ("mediaErrors",     _cli_int),
    "prefail error count":    ("prefailErrors",   _cli_int),
    "other error count":      ("otherErrors",     _cli_int),
}


def _parse_pdinfo(text: str) -> list[dict]:
    """Parse `ipmcget -d pdinfo -v <n> all` into one dict per physical drive.

    `id` is the drive's handle for `ipmcset -d locate` - NOT its slot number,
    which is a different thing that pdinfo filters by but does not print. Get
    that wrong and you blink the wrong bay."""
    drives: list[dict] = []
    cur: dict | None = None
    in_details = False

    for line in (text or "").split("\n"):
        if _is_rule(line) or not line.strip():
            continue
        if _PD_HEADER_RE.match(line):
            cur = {"details": []}
            drives.append(cur)
            in_details = False
            continue
        if cur is None:
            continue

        if ":" in line:
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "details":
                in_details = True   # reasons follow on their own indented lines
                continue
            in_details = False
            mapped = _PD_FIELDS.get(key)
            if mapped:
                field, cast = mapped
                cur[field] = cast(value) if value else None
        elif in_details:
            cur["details"].append(line.strip())

    return [d for d in drives if d.get("id") is not None]


_RAID_FIELDS = {
    "controller name":  "name",
    "controller type":  "type",
    "component name":   "componentName",
    "controller mode":  "mode",
    "controller health": "health",
    "firmware version": "firmware",
    "memory size":      "memory",
    "device interface": "interface",
    "bbu status":       "bbuStatus",
    "bbu type":         "bbuType",
    "bbu health":       "bbuHealth",
}


def _parse_raidinfo(text: str) -> list[dict]:
    """Parse `ipmcget -d raid -v all`. Only column-0 lines are read, which is
    what keeps the indented per-PHY error counters - eight blocks of four
    zeros - out of the controller's own fields."""
    ctrls: list[dict] = []
    cur: dict | None = None

    for line in (text or "").split("\n"):
        if _is_rule(line) or not line.strip():
            continue
        m = _RAID_HEADER_RE.search(line)
        if m:
            cur = {"index": int(m.group(1))}
            ctrls.append(cur)
            continue
        if cur is None or line[:1].isspace():
            continue   # indented => inside the PHY sub-block
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        field = _RAID_FIELDS.get(key.strip().lower())
        if field and value.strip():
            cur[field] = value.strip()

    return ctrls


class RedfishAdapter(BaseAdapter):
    # Redfish exposes both a graceful (GracefulShutdown) and a forced (ForceOff)
    # power-down - see _RESET_TYPES - so both are valid UPS-shutdown targets.
    SHUTDOWN_ACTIONS = ["graceful_shutdown", "power_off"]

    # One adapter class serves redfish / ilo / idrac / ibmc. The base requirement
    # is HTTPS on the configured port. Huawei iBMC gets an extra SNMPv3 hint
    # added at runtime - see `requirements()` - because Redfish 1.0 there
    # doesn't expose CPU model / DIMM type / PCIe inventory and we backfill
    # via the Huawei MIB.
    REQUIREMENTS = [
        {
            "service": "HTTPS (Redfish)",
            "transport": "redfish",
            "port": 443,
            "description": "BMC Redfish service root + Systems/Chassis subtrees",
            "required": True,
        },
    ]

    # iBMC-specific extension surfaced when the user picks the `ibmc` adapter
    # type. We can't introspect manufacturer from credentials alone, so the
    # endpoint layer pre-injects this when adapter_type=='ibmc'.
    IBMC_EXTRA_REQUIREMENTS = [
        {
            "service": "SNMPv3",
            "transport": "snmpv3",
            "port": 161,
            "description": "Backfills CPU model, DIMM type, PCIe inventory not exposed via Redfish 1.0.2",
            "required": False,
        },
    ]

    # The Config tab's fan control talks to iBMC's `ipmcget`/`ipmcset` shell -
    # Redfish 1.0.2 on this generation has no thermal-control action at all.
    # Optional: without it the box just loses the Config tab.
    IBMC_SSH_REQUIREMENT = {
        "service": "SSH (iBMC CLI)",
        "transport": "tcp",
        "port": 22,
        "description": "ipmcget/ipmcset - fan mode and speed (no Redfish equivalent on iBMC)",
        "required": False,
    }

    def requirements(self) -> list[dict]:
        port = int(self.credentials.get("port") or 443)
        out = [{**r, "port": port} for r in self.REQUIREMENTS]
        if self.adapter_type == "ibmc":
            snmp_port = int(self.credentials.get("snmp_port") or 161)
            out += [{**r, "port": snmp_port} for r in self.IBMC_EXTRA_REQUIREMENTS]
            if self._ibmc_cli_enabled():
                out.append({**self.IBMC_SSH_REQUIREMENT, "port": self._ibmc_ssh_port()})
        return out

    def __init__(self, hostname: str, credentials: dict):
        super().__init__(hostname, credentials)
        self.username = credentials.get("username", "admin")
        self.password = credentials.get("password", "")
        self.port     = int(credentials.get("port", 443))
        self.base     = f"https://{hostname}:{self.port}"
        # Some vendors use /redfish/v1/Systems/System.Embedded.1 (Dell), or /1 (HP/Huawei)
        self.system_id = credentials.get("system_id", "1")
        # Filled lazily when Basic Auth gets a 401 (Huawei iBMC rejects Basic).
        self._auth_token: str | None = None
        self._session_uri: str | None = None
        # System object cache - vendors disagree on subcollection paths, so we
        # fetch the System once and follow @odata.id links instead of guessing.
        self._system_cache: dict | None = None
        # Huawei iBMC corrupts response bodies under concurrent fan-out - see
        # _members(). Set to a Semaphore(1) once we know the box is a Huawei.
        self._members_sem: asyncio.Semaphore | None = None
        # One httpx client per adapter instance (one poll cycle). Reusing it
        # keeps the TCP+TLS connection alive across the many GETs a poll makes,
        # instead of paying a fresh handshake per request - a big win on slow
        # BMC stacks (Cisco Redfish ~3s/GET). Closed in close().
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(verify=False, timeout=15)
        return self._http

    def get_supported_cache_keys(self) -> list[str]:
        keys = ["status", "hardware", "storage", "network", "power", "sensors"]
        # `config` is the iBMC CLI read-back (fan mode / level / timeout). Only
        # Huawei has the ipmcget shell, and only when the user hasn't turned the
        # CLI off - otherwise every poll would pay an SSH connect timeout for a
        # key nothing can render.
        if self.adapter_type == "ibmc" and self._ibmc_cli_enabled():
            keys.append("config")
        return keys

    # ── HTTP helpers ──────────────────────────────────────────────────────────

    async def _login(self) -> None:
        """POST to SessionService for an X-Auth-Token. Required for Huawei iBMC.
        Save the Location header so close() can DELETE the session - Huawei
        enforces a low concurrent-session limit (~4) and will reject new logins
        with `SessionLimitExceeded` if we leak."""
        c = self._client()
        r = await c.post(
            f"{self.base}/redfish/v1/SessionService/Sessions",
            json={"UserName": self.username, "Password": self.password},
            headers={"Content-Type": "application/json"},
        )
        r.raise_for_status()
        self._auth_token  = r.headers.get("X-Auth-Token")
        self._session_uri = r.headers.get("Location")

    async def close(self) -> None:
        try:
            if self._auth_token and self._session_uri:
                # Location can be a full URL or an absolute path; keep the path.
                path = self._session_uri
                if path.startswith("http"):
                    path = path.split("/", 3)[-1]
                    if not path.startswith("/"):
                        path = "/" + path
                try:
                    await self._client().delete(
                        f"{self.base}{path}",
                        headers={"X-Auth-Token": self._auth_token},
                    )
                except Exception:
                    pass  # best-effort; session will time out on its own
                self._auth_token = None
                self._session_uri = None
        finally:
            if self._http is not None:
                await self._http.aclose()
                self._http = None

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        headers = kwargs.pop("headers", {}) or {}
        headers.setdefault("Accept", "application/json")

        c = self._client()
        if self._auth_token:
            headers["X-Auth-Token"] = self._auth_token
            auth = None
        else:
            auth = (self.username, self.password)

        r = await c.request(method, f"{self.base}{path}", headers=headers, auth=auth, **kwargs)

        # Basic Auth rejected → fall back to session auth, retry once.
        if r.status_code == 401 and not self._auth_token:
            await self._login()
            headers["X-Auth-Token"] = self._auth_token
            r = await c.request(method, f"{self.base}{path}", headers=headers, **kwargs)

        r.raise_for_status()
        return r.json() if r.content else {}

    async def _get(self, path: str) -> dict:
        return await self._request("GET", path)

    async def _post(self, path: str, data: dict) -> dict:
        return await self._request("POST", path, json=data,
                                   headers={"Content-Type": "application/json"})

    async def _members(self, collection: dict) -> list[dict]:
        # Huawei iBMC mis-routes concurrent Redfish responses (e.g. DIMM010's
        # GET returns DIMM030's JSON body) at any fan-out > 1, with no
        # deterministic ceiling - caps of 2, 4, and 8 all scramble in some
        # trials. Serialise on Huawei; everywhere else stays full-parallel.
        sem = self._members_sem
        if sem is None:
            tasks = [self._get(m["@odata.id"]) for m in collection.get("Members", [])]
        else:
            async def _gated(uri: str):
                async with sem:
                    return await self._get(uri)
            tasks = [_gated(m["@odata.id"]) for m in collection.get("Members", [])]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return [r for r in results if not isinstance(r, Exception)]

    async def _system(self, sid: str) -> dict:
        if self._system_cache is None:
            self._system_cache = await self._get(f"/redfish/v1/Systems/{sid}")
            if (self._system_cache.get("Manufacturer") or "").lower().startswith("huawei"):
                self._members_sem = asyncio.Semaphore(1)
        return self._system_cache

    # ── fetch implementations ─────────────────────────────────────────────────

    async def fetch(self, cache_key: str) -> Any:
        sid = self.system_id
        if cache_key == "status":   return await self._status(sid)
        if cache_key == "hardware": return await self._hardware(sid)
        if cache_key == "storage":  return await self._storage(sid)
        if cache_key == "network":  return await self._network(sid)
        if cache_key == "power":    return await self._power()
        if cache_key == "sensors":  return await self._sensors()
        if cache_key == "config":   return await self._ibmc_config()
        raise ValueError(f"Unknown cache key: {cache_key!r}")

    async def _status(self, sid: str) -> dict:
        # Use _system() so the System object is fetched once per poll (status is
        # the first key) and cached for hardware/power/sensors - and so the
        # Huawei members-semaphore is armed on this first call rather than
        # whichever key happens to hit _system() first.
        s = await self._system(sid)
        manufacturer = s.get("Manufacturer", "")
        model        = s.get("Model", "")

        # Manager / BMC enrichment - firmware version and management IP. Best-
        # effort: any failure leaves the field null.
        bmc_firmware = ""
        bmc_ip       = ""
        try:
            mgr = await self._first_manager()
            if mgr:
                bmc_firmware = mgr.get("FirmwareVersion", "") or ""
                bmc_ip = await self._first_bmc_ipv4(mgr) or ""
        except Exception:
            pass

        # Huawei System.Model is the marketing/configuration name (e.g.
        # "FusionStorage File/Object Node"); the real hardware platform comes
        # from the private MIB. Only swap in the SNMP value when present and
        # non-trivial (the OID returns "0" or empty on some firmwares).
        if manufacturer.lower().startswith("huawei"):
            try:
                real = await self._huawei_chassis_model()
                if real and real != "0":
                    model = real
            except Exception:
                pass

        return {
            "online":       True,
            "manufacturer": manufacturer,
            "model":        model,
            "hostname":     s.get("HostName", ""),
            "serial":       s.get("SerialNumber", ""),
            "powerState":   s.get("PowerState", ""),
            "health":       s.get("Status", {}).get("Health", ""),
            "bmcIp":        bmc_ip,
            "bmcFirmware":  bmc_firmware,
            "biosVersion":  s.get("BiosVersion", ""),
            "uuid":         s.get("UUID", ""),
        }

    async def _first_manager(self) -> dict | None:
        """Return the first Manager (BMC) object, or None if absent."""
        idx = await self._get("/redfish/v1/Managers")
        for member in (idx.get("Members") or []):
            url = member.get("@odata.id")
            if url:
                return await self._get(url)
        return None

    async def _first_bmc_ipv4(self, mgr: dict) -> str | None:
        """Walk Manager.EthernetInterfaces for the first non-link-local IPv4."""
        eth_url = (mgr.get("EthernetInterfaces") or {}).get("@odata.id")
        if not eth_url:
            return None
        eth_idx = await self._get(eth_url)
        for em in (eth_idx.get("Members") or []):
            url = em.get("@odata.id")
            if not url:
                continue
            iface = await self._get(url)
            for entry in (iface.get("IPv4Addresses") or []):
                addr = entry.get("Address") or ""
                if addr and not addr.startswith(("0.", "169.254.", "127.")):
                    return addr
        return None

    async def _huawei_chassis_model(self) -> str | None:
        """SNMPv3 GET on hwSysModelType for the actual hardware platform.
        Reuses the same auth setup as _huawei_enrich (iBMC's local user
        doubles as the SNMPv3 USM user)."""
        snmp = await self._huawei_snmp_setup()
        if not snmp:
            return None
        engine, usm, transport, ps = snmp
        try:
            it = ps.get_cmd(
                engine, usm, transport, ps.ContextData(),
                ps.ObjectType(ps.ObjectIdentity(self._HUAWEI_CHASSIS_MODEL_OID)),
            )
            err_ind, err_stat, _err_idx, vbs = await it
            if err_ind or err_stat:
                return None
            for _name, value in vbs:
                s = str(value).strip()
                return s or None
        except Exception:
            return None
        return None

    # Huawei iBMC (Redfish 1.0.2) leaves Processor.Model as the literal stub
    # "Central Processor" and exposes no Description and no Oem extension. The
    # only identifier it provides is a raw CPUID dump in ProcessorID (note the
    # all-caps "ID" - non-spec; the standard field is "ProcessorId"). When the
    # Model field is unusable we decode that dump into a microarch codename.
    _GENERIC_CPU_MODEL = {"", "central processor", "cpu", "processor"}

    # Intel family 6 model -> microarch codename. Trimmed to anything plausibly
    # alive in a homelab BMC (Nehalem onward). Source: Intel SDM Vol. 4.
    _INTEL_F6_MICROARCH = {
        0x1A: "Nehalem-EP", 0x1E: "Nehalem", 0x1F: "Nehalem", 0x2E: "Nehalem-EX",
        0x25: "Westmere", 0x2C: "Westmere-EP", 0x2F: "Westmere-EX",
        0x2A: "Sandy Bridge", 0x2D: "Sandy Bridge-EP",
        0x3A: "Ivy Bridge", 0x3E: "Ivy Bridge-EP",
        0x3C: "Haswell", 0x3F: "Haswell-EP", 0x45: "Haswell", 0x46: "Haswell",
        0x3D: "Broadwell", 0x47: "Broadwell-H", 0x4F: "Broadwell-EP", 0x56: "Broadwell-DE",
        0x4E: "Skylake", 0x5E: "Skylake", 0x55: "Skylake-SP",
        0x66: "Cannon Lake",
        0x6A: "Ice Lake-SP", 0x6C: "Ice Lake-D", 0x7D: "Ice Lake", 0x7E: "Ice Lake",
        0x8C: "Tiger Lake", 0x8D: "Tiger Lake-H",
        0x8E: "Kaby/Coffee Lake", 0x9E: "Kaby/Coffee Lake",
        0xA5: "Comet Lake", 0xA6: "Comet Lake", 0xA7: "Rocket Lake",
        0x97: "Alder Lake", 0x9A: "Alder Lake", 0xBA: "Raptor Lake", 0xBF: "Raptor Lake",
        0x8F: "Sapphire Rapids", 0xCF: "Emerald Rapids",
        0xAA: "Meteor Lake", 0xAD: "Granite Rapids", 0xAE: "Granite Rapids",
        0xC6: "Sierra Forest",
    }
    _AMD_FAMILY_MICROARCH = {
        0x15: "Bulldozer/Piledriver", 0x16: "Jaguar/Puma",
        0x17: "Zen/Zen+/Zen 2", 0x19: "Zen 3/Zen 4", 0x1A: "Zen 5",
    }

    @classmethod
    def _decode_cpuid(cls, regs: str, manufacturer: str | None) -> str | None:
        # IdentificationRegisters is 8 little-endian bytes: EAX (0..3) and
        # EDX (4..7) from CPUID leaf 1. We only need EAX for family/model.
        parts = re.split(r"[-:\s]+", (regs or "").strip())
        try:
            b = [int(p, 16) for p in parts[:4]]
        except ValueError:
            return None
        if len(b) < 4:
            return None
        eax = b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)
        base_model  = (eax >> 4)  & 0xF
        base_family = (eax >> 8)  & 0xF
        ext_model   = (eax >> 16) & 0xF
        ext_family  = (eax >> 20) & 0xFF
        family = base_family + (ext_family if base_family == 0xF else 0)
        model  = (ext_model << 4) | base_model if base_family in (0x6, 0xF) else base_model
        vendor = (manufacturer or "").lower()
        if "intel" in vendor:
            arch = cls._INTEL_F6_MICROARCH.get(model) if family == 0x6 else None
            return f"Intel {arch}" if arch else f"Intel (family {family:#x}, model {model:#x})"
        if "amd" in vendor or "advanced micro" in vendor:
            arch = cls._AMD_FAMILY_MICROARCH.get(family)
            return f"AMD {arch}" if arch else f"AMD (family {family:#x}, model {model:#x})"
        return f"family {family:#x}, model {model:#x}"

    @classmethod
    def _cpu_model(cls, cpu: dict) -> str | None:
        for candidate in (cpu.get("Model"), cpu.get("Description")):
            s = (candidate or "").strip()
            if s and s.lower() not in cls._GENERIC_CPU_MODEL:
                return s
        pid = cpu.get("ProcessorID") or cpu.get("ProcessorId") or {}
        regs = pid.get("IdentificationRegisters") or pid.get("VendorId")
        if regs:
            decoded = cls._decode_cpuid(regs, cpu.get("Manufacturer"))
            if decoded:
                return decoded
        return (cpu.get("Model") or "").strip() or None

    # Huawei Server MIB:
    #   .15.50.1.4.{cpuIdx}      hwCPUInfoModelName  e.g. "Intel(R) Xeon(R) ..."
    #   .16.50.1.10.{memIdx}     hwMemoryInfoLocation slot name e.g. "DIMM000",
    #                                                  or "0" for an empty/absent slot
    #   .16.50.1.11.{memIdx}     hwMemoryInfoType     e.g. "DDR4"
    # (Neighbouring .15.50.1.7.x is a *status* int, not a name - don't use it.)
    _HUAWEI_CPU_MODEL_OID    = "1.3.6.1.4.1.2011.2.235.1.1.15.50.1.4"
    _HUAWEI_MEM_SLOT_OID     = "1.3.6.1.4.1.2011.2.235.1.1.16.50.1.10"
    _HUAWEI_MEM_TYPE_OID     = "1.3.6.1.4.1.2011.2.235.1.1.16.50.1.11"
    # System.Model on iBMC carries the marketing string (e.g. "FusionStorage
    # File/Object Node"). The actual hardware platform (e.g. "5288 V3") lives
    # on hwSysModelType in the private MIB.
    _HUAWEI_CHASSIS_MODEL_OID = "1.3.6.1.4.1.2011.2.235.1.1.1.6.0"

    # PCIe card inventory at .19.50.1.X. Discovered by walking on a
    # FusionStorage 5288 V3:
    #   .19.50.1.2.X  hwPCIeCardManufacturer  e.g. "Huawei"
    #   .19.50.1.3.X  hwPCIeCardBoardId       Huawei internal code, e.g. "BC11HGSE"
    #   .19.50.1.4.X  hwPCIeCardSerialNumber  e.g. "022BJKCNJ6004468"
    #   .19.50.1.9.X  hwPCIeCardName          friendly name when present, else
    #                                          falls back to the system marketing
    #                                          string (e.g. "FusionStorage File/
    #                                          Object Node") for embedded NICs
    # Use Col 9 when meaningful, fall back to Col 3 (BoardId) when it's empty
    # or matches the system-level marketing name.
    _HUAWEI_PCIE_BASE        = "1.3.6.1.4.1.2011.2.235.1.1.19.50.1"
    _HUAWEI_PCIE_MFG_OID     = _HUAWEI_PCIE_BASE + ".2"
    _HUAWEI_PCIE_BOARDID_OID = _HUAWEI_PCIE_BASE + ".3"
    _HUAWEI_PCIE_SERIAL_OID  = _HUAWEI_PCIE_BASE + ".4"
    _HUAWEI_PCIE_NAME_OID    = _HUAWEI_PCIE_BASE + ".9"
    # PSU subtree (.6.50). Discovered by walking the Huawei MIB on a
    # FusionStorage node; col 4 = model name, col 6 = rated W, col 8 = live
    # input watts, col 13 = "PS1"/"PS2". No output-watts column exists on
    # this firmware - only input. Sum of col 8 across PSUs ≈
    # PowerControl[0].PowerConsumedWatts (~6W of measurement noise).
    _HUAWEI_PSU_INPUT_OID    = "1.3.6.1.4.1.2011.2.235.1.1.6.50.1.8"

    async def _huawei_snmp_setup(self):
        """Build (engine, usm, transport, pysnmp-module) for SNMPv3 against
        this iBMC. Returns None if creds aren't sufficient, pysnmp isn't
        installed, or the transport can't be created. Defaults to reusing the
        Redfish username/password (iBMC's local user typically doubles as the
        SNMPv3 USM user). Per-device overrides via snmp_user / snmp_auth_pass /
        snmp_priv_pass / snmp_port / snmp_auth_proto / snmp_priv_proto."""
        user      = self.credentials.get("snmp_user") or self.username
        auth_pass = self.credentials.get("snmp_auth_pass") or self.password
        priv_pass = self.credentials.get("snmp_priv_pass") or self.password
        port      = int(self.credentials.get("snmp_port", 161))
        if not (user and auth_pass and priv_pass):
            return None
        try:
            from pysnmp.hlapi.v3arch import asyncio as ps
        except Exception:
            return None
        auth_map = {
            "sha": ps.USM_AUTH_HMAC96_SHA, "sha1": ps.USM_AUTH_HMAC96_SHA,
            "md5": ps.USM_AUTH_HMAC96_MD5,
            "sha224": ps.USM_AUTH_HMAC128_SHA224, "sha256": ps.USM_AUTH_HMAC192_SHA256,
            "sha384": ps.USM_AUTH_HMAC256_SHA384, "sha512": ps.USM_AUTH_HMAC384_SHA512,
        }
        priv_map = {
            "aes": ps.USM_PRIV_CFB128_AES, "aes128": ps.USM_PRIV_CFB128_AES,
            "aes192": ps.USM_PRIV_CFB192_AES, "aes256": ps.USM_PRIV_CFB256_AES,
            "des": ps.USM_PRIV_CBC56_DES,
        }
        auth_name  = str(self.credentials.get("snmp_auth_proto", "sha")).lower()
        priv_name  = str(self.credentials.get("snmp_priv_proto", "aes")).lower()
        auth_proto = auth_map.get(auth_name, ps.USM_AUTH_HMAC96_SHA)
        priv_proto = priv_map.get(priv_name, ps.USM_PRIV_CFB128_AES)

        # Reuse a cached engine/USM/transport if we've built one for this exact
        # identity - see _SNMP_SETUP_CACHE comment at module level. This is the
        # whole point of the fix: one engine for the life of the process instead
        # of one per poll.
        cache_key = (self.hostname, port, user, auth_pass, priv_pass, auth_name, priv_name)
        cached = _SNMP_SETUP_CACHE.get(cache_key)
        if cached is not None:
            engine, usm, transport = cached
            return engine, usm, transport, ps
        try:
            engine    = ps.SnmpEngine()
            usm       = ps.UsmUserData(user, auth_pass, priv_pass,
                                       authProtocol=auth_proto, privProtocol=priv_proto)
            transport = await ps.UdpTransportTarget.create((self.hostname, port), timeout=4, retries=1)
        except Exception:
            return None
        _SNMP_SETUP_CACHE[cache_key] = (engine, usm, transport)
        return engine, usm, transport, ps

    async def _huawei_enrich(self, cpus: list[dict], memory: list[dict]) -> None:
        """Overlay vendor SNMP data onto the Redfish-derived CPU/memory dicts.
        Best-effort: any failure (no creds, timeout, etc.) leaves the existing
        Redfish/CPUID values in place."""
        setup = await self._huawei_snmp_setup()
        if not setup:
            return
        engine, usm, transport, ps = setup
        try:
            cpu_ids = [c["id"] for c in cpus if c.get("id")]
            snmp_cpus, snmp_mem = await asyncio.gather(
                self._snmp_cpu_models(engine, usm, transport, ps, cpu_ids),
                self._snmp_memory_fields(engine, usm, transport, ps),
                return_exceptions=True,
            )
            if isinstance(snmp_cpus, dict):
                for c in cpus:
                    if (m := snmp_cpus.get(c.get("id"))):
                        c["model"] = m
            if isinstance(snmp_mem, dict):
                for m in memory:
                    rid = m.get("id") or m.get("name") or ""
                    # Redfish ID is e.g. "mainboardDIMM000"; SNMP keys by the
                    # bare slot suffix "DIMM000". Match by suffix.
                    for slot, fields in snmp_mem.items():
                        if rid.endswith(slot):
                            if fields.get("type"):     m["type"] = fields["type"]
                            if fields.get("location"): m["location"] = fields["location"]
                            break
        finally:
            # Intentionally do NOT close_dispatcher(): the engine/transport are
            # cached and reused across poll cycles by _huawei_snmp_setup. Closing
            # would break the next reuse, and the old per-poll create+close cycle
            # was the leak itself (pysnmp 7.x: unbounded RAM growth + a pinned
            # CPU core from orphaned asyncio transports).
            pass

    @staticmethod
    async def _snmp_cpu_models(engine, usm, transport, ps, cpu_ids: list[str]) -> dict[str, str]:
        if not cpu_ids:
            return {}
        ctx = ps.ContextData()
        tasks = [
            ps.get_cmd(engine, usm, transport, ctx,
                       ps.ObjectType(ps.ObjectIdentity(f"{RedfishAdapter._HUAWEI_CPU_MODEL_OID}.{cid}")))
            for cid in cpu_ids
        ]
        out: dict[str, str] = {}
        # return_exceptions=True so one failed CPU GET doesn't abort the whole
        # gather (which would propagate up and drop *all* CPU model overlays,
        # not just the one that failed).
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for cid, res in zip(cpu_ids, results):
            if isinstance(res, Exception):
                continue
            errInd, errStat, _i, vbs = res
            if errInd or errStat:
                continue
            for _name, val in vbs:
                s = val.prettyPrint().strip()
                if s and not s.startswith("No Such"):
                    out[cid] = s
        return out

    async def _huawei_enrich_power(self, supplies: list[dict]) -> None:
        """Overlay live input wattage onto each PSU dict from the Huawei
        server MIB. iBMC Redfish 1.0.2 returns null for `LastPowerOutputWatts`,
        `PowerOutputWatts`, and `Oem.Huawei.PowerOutputWatts` on this
        firmware, so SNMP is the only path for per-PSU power. Per-PSU
        *output* watts aren't exposed on the MIB either; only `inputWatts`
        is populated. The chassis total stays in `consumedWatts` from the
        Redfish PowerControl block."""
        setup = await self._huawei_snmp_setup()
        if not setup:
            return
        engine, usm, transport, ps = setup
        try:
            ctx = ps.ContextData()
            powers: dict[str, str] = {}
            async for errInd, errStat, _i, vbs in ps.walk_cmd(
                engine, usm, transport, ctx,
                ps.ObjectType(ps.ObjectIdentity(self._HUAWEI_PSU_INPUT_OID)),
                lexicographicMode=False,
            ):
                if errInd or errStat:
                    break
                for name, val in vbs:
                    idx = str(name).rsplit(".", 1)[-1]
                    powers[idx] = val.prettyPrint().strip()
            # Map by ordinal: SNMP row 1 → Redfish supplies[0], etc. iBMC
            # returns bays in stable order so this matches without a
            # name-based join.
            for i, supply in enumerate(supplies):
                raw = powers.get(str(i + 1))
                if raw is None:
                    continue
                try:
                    supply["inputWatts"] = float(raw)
                except (TypeError, ValueError):
                    pass
        finally:
            # Intentionally do NOT close_dispatcher(): the engine/transport are
            # cached and reused across poll cycles by _huawei_snmp_setup. Closing
            # would break the next reuse, and the old per-poll create+close cycle
            # was the leak itself (pysnmp 7.x: unbounded RAM growth + a pinned
            # CPU core from orphaned asyncio transports).
            pass

    async def _huawei_pcie_cards(self) -> list[dict]:
        """Walk the Huawei PCIe inventory table and return a list of
        `{id, manufacturer, model, boardId, serial, class}` dicts. The system
        marketing name (e.g. "FusionStorage File/Object Node") is filtered out
        of `model` and replaced by the Huawei BoardId - embedded NICs that
        don't carry a friendly name fall back to that. Best-effort: returns
        [] on any SNMP failure."""
        setup = await self._huawei_snmp_setup()
        if not setup:
            return []
        engine, usm, transport, ps = setup
        # System marketing name leaks into the per-card "Name" column for
        # cards that have no proper friendly label. We compare against the
        # Redfish System.Model so we know to drop it.
        sys_model = (self._system_cache or {}).get("Model", "") or ""
        try:
            mfg, board_id, serial, name = await asyncio.gather(
                self._snmp_walk_column(engine, usm, transport, ps, self._HUAWEI_PCIE_MFG_OID),
                self._snmp_walk_column(engine, usm, transport, ps, self._HUAWEI_PCIE_BOARDID_OID),
                self._snmp_walk_column(engine, usm, transport, ps, self._HUAWEI_PCIE_SERIAL_OID),
                self._snmp_walk_column(engine, usm, transport, ps, self._HUAWEI_PCIE_NAME_OID),
                return_exceptions=True,
            )
        finally:
            # Intentionally do NOT close_dispatcher(): the engine/transport are
            # cached and reused across poll cycles by _huawei_snmp_setup. Closing
            # would break the next reuse, and the old per-poll create+close cycle
            # was the leak itself (pysnmp 7.x: unbounded RAM growth + a pinned
            # CPU core from orphaned asyncio transports).
            pass

        def _safe(d):
            return d if isinstance(d, dict) else {}

        mfg, board_id, serial, name = _safe(mfg), _safe(board_id), _safe(serial), _safe(name)
        all_indices = sorted(set(mfg) | set(board_id) | set(serial) | set(name), key=lambda x: int(x) if x.isdigit() else 9999)

        out: list[dict] = []
        for idx in all_indices:
            bid = (board_id.get(idx) or "").strip()
            raw_name = (name.get(idx) or "").strip()
            # Drop system-marketing-name fallbacks; use BoardId in their place.
            if raw_name and raw_name == sys_model:
                raw_name = ""
            model = raw_name or bid
            if not model:
                continue
            out.append({
                "id":            idx,
                "manufacturer":  (mfg.get(idx) or "").strip() or None,
                "model":         model,
                "boardId":       bid or None,
                "serial":        (serial.get(idx) or "").strip() or None,
                "class":         self._classify_pcie_card(bid, raw_name),
            })
        return out

    @staticmethod
    async def _snmp_walk_column(engine, usm, transport, ps, oid: str) -> dict[str, str]:
        """Walk a single SNMP column, return {row-index: stringified-value}."""
        out: dict[str, str] = {}
        async for errInd, errStat, _i, vbs in ps.walk_cmd(
            engine, usm, transport, ps.ContextData(),
            ps.ObjectType(ps.ObjectIdentity(oid)),
            lexicographicMode=False,
        ):
            if errInd or errStat:
                break
            for name, val in vbs:
                idx = str(name).rsplit(".", 1)[-1]
                out[idx] = val.prettyPrint().strip()
        return out

    @staticmethod
    def _classify_pcie_card(board_id: str, model: str) -> str | None:
        """Heuristic card classifier used to populate the Class column.
        Pattern-matches Huawei BoardId prefixes (BC1x = NIC, BC5x/BC6x = RAID,
        BC8x = GPU) and falls back to scanning the friendly model string for
        common keywords."""
        bid = (board_id or "").upper()
        mdl = (model or "").upper()
        if any(s in mdl for s in ("RAID", "MEGARAID", "HBA", "SR430", "SR440", "SR130", "SR150", "SR160")):
            return "RAID"
        if any(s in mdl for s in ("ETHERNET", "GBASE", "10GE", "25GE", "40GE", "100GE", "NIC")):
            return "Network"
        if "GPU" in mdl or "TESLA" in mdl or "INFINIBAND" in mdl:
            return "GPU/Accel"
        if bid.startswith("BC1") or bid.startswith("BC2"):
            return "Network"
        if bid.startswith("BC5") or bid.startswith("BC6"):
            return "RAID"
        if bid.startswith("BC8"):
            return "GPU/Accel"
        return None

    @staticmethod
    async def _snmp_memory_fields(engine, usm, transport, ps) -> dict[str, dict]:
        async def _walk(oid: str) -> dict[str, str]:
            out: dict[str, str] = {}
            async for errInd, errStat, _i, vbs in ps.walk_cmd(
                engine, usm, transport, ps.ContextData(),
                ps.ObjectType(ps.ObjectIdentity(oid)),
                lexicographicMode=False,
            ):
                if errInd or errStat:
                    break
                for name, val in vbs:
                    idx = str(name).rsplit(".", 1)[-1]
                    out[idx] = val.prettyPrint().strip()
            return out

        slots, types = await asyncio.gather(
            _walk(RedfishAdapter._HUAWEI_MEM_SLOT_OID),
            _walk(RedfishAdapter._HUAWEI_MEM_TYPE_OID),
        )
        result: dict[str, dict] = {}
        for idx, slot in slots.items():
            # iBMC fills unpopulated slots with "0" - skip those.
            if not slot or slot == "0":
                continue
            result[slot] = {"location": slot, "type": types.get(idx) or None}
        return result

    async def _hardware(self, sid: str) -> dict:
        sys = await self._system(sid)
        proc_uri = (sys.get("Processors") or {}).get("@odata.id") or f"/redfish/v1/Systems/{sid}/Processors"
        mem_uri  = (sys.get("Memory")     or {}).get("@odata.id") or f"/redfish/v1/Systems/{sid}/Memory"
        proc_col, mem_col = await asyncio.gather(
            self._get(proc_uri),
            self._get(mem_uri),
            return_exceptions=True,
        )

        cpus = []
        if not isinstance(proc_col, Exception):
            for cpu in await self._members(proc_col):
                cpus.append({
                    "id":         cpu.get("Id"),
                    "model":      self._cpu_model(cpu),
                    "manufacturer":cpu.get("Manufacturer"),
                    "totalCores": cpu.get("TotalCores"),
                    "totalThreads":cpu.get("TotalThreads"),
                    "maxSpeedMHz":cpu.get("MaxSpeedMHz"),
                    "arch":       cpu.get("ProcessorArchitecture"),
                    "health":     cpu.get("Status", {}).get("Health"),
                })

        memory = []
        if not isinstance(mem_col, Exception):
            for dimm in await self._members(mem_col):
                if dimm.get("Status", {}).get("State") == "Enabled":
                    memory.append({
                        "id":          dimm.get("Id"),
                        "name":        dimm.get("Name"),
                        "capacityMiB": dimm.get("CapacityMiB"),
                        "speedMHz":    dimm.get("OperatingSpeedMhz"),
                        "type":        dimm.get("MemoryDeviceType"),
                        "manufacturer":dimm.get("Manufacturer"),
                        "serial":      dimm.get("SerialNumber"),
                        "partNumber":  dimm.get("PartNumber"),
                    })

        # Huawei iBMC's Redfish 1.0 schema is so thin that CPU model strings,
        # DIMM type, and DIMM slot location are all missing. Overlay them from
        # the Huawei Server MIB over SNMPv3. Gated on the System Manufacturer
        # to avoid per-poll SNMP timeouts on iLO / iDRAC.
        pcie: list[dict] = []
        if (sys.get("Manufacturer") or "").lower().startswith("huawei"):
            await self._huawei_enrich(cpus, memory)
            # iBMC Redfish 1.0.2 has no PCIeDevices endpoint at all. The
            # Huawei MIB has the inventory; surface it here so the Hardware
            # tab's PCIe sub-tab is populated.
            try:
                pcie = await self._huawei_pcie_cards()
            except Exception:
                pcie = []

        return {"cpus": cpus, "memory": memory, "pcie": pcie}

    async def _storage(self, sid: str) -> dict:
        # Huawei iBMC reports this collection at /Systems/{sid}/Storages (with
        # an 's'), not the standard /Storage. Follow the link from the System
        # object so we don't hardcode either spelling.
        sys = await self._system(sid)
        storage_uri = (sys.get("Storage") or {}).get("@odata.id") or f"/redfish/v1/Systems/{sid}/Storage"
        try:
            col = await self._get(storage_uri)
        except Exception as e:
            return {"error": str(e)}

        controllers: list[dict] = []
        disks: list[dict] = []

        for ctrl in await self._members(col):
            controllers.append({
                "id":     ctrl.get("Id"),
                "name":   ctrl.get("Name"),
                "health": ctrl.get("Status", {}).get("Health"),
            })
            drive_refs = ctrl.get("Drives", [])
            drive_tasks = [self._get(ref["@odata.id"]) for ref in drive_refs]
            drive_results = await asyncio.gather(*drive_tasks, return_exceptions=True)
            for dr in drive_results:
                if isinstance(dr, Exception):
                    continue
                cap = dr.get("CapacityBytes") or 0
                disks.append({
                    "id":               dr.get("Id"),
                    "name":             dr.get("Name"),
                    "model":            dr.get("Model"),
                    "manufacturer":     dr.get("Manufacturer"),
                    "serial":           dr.get("SerialNumber"),
                    "capacityBytes":    cap,
                    "capacityGB":       round(cap / 1e9, 1),
                    "mediaType":        dr.get("MediaType"),
                    "protocol":         dr.get("Protocol"),
                    "health":           dr.get("Status", {}).get("Health"),
                    "rotationRPM":      dr.get("RotationSpeedRPM"),
                    "failurePredicted": dr.get("FailurePredicted", False),
                })

        # Huawei iBMC's StorageController collection has no Manufacturer or
        # Model on this firmware - the controller name is the literal
        # "Storage", which is useless in the UI. Pull the actual RAID card
        # model from the PCIe MIB and inject it as the controller's `model`
        # field. The frontend renders `c.model || c.name`, so this surfaces
        # without further changes.
        if (sys.get("Manufacturer") or "").lower().startswith("huawei") and controllers:
            try:
                cards = await self._huawei_pcie_cards()
            except Exception:
                cards = []
            raid = next((c for c in cards if c.get("class") == "RAID"), None)
            if raid:
                for ctrl in controllers:
                    nm = (ctrl.get("name") or "").strip().lower()
                    if not ctrl.get("model") and nm in ("", "storage"):
                        ctrl["model"]        = raid["model"]
                        ctrl["manufacturer"] = raid.get("manufacturer")
                        ctrl["boardId"]      = raid.get("boardId")

        result = {"controllers": controllers, "disks": disks}

        # Redfish 1.0.2 names the controller "Storage" and gives drives with no
        # temperature, no error counts and no reason behind a bad health. The
        # CLI has all three - and the drive id that `locate` takes, which
        # exists nowhere else.
        if self.adapter_type == "ibmc" and self._ibmc_cli_enabled():
            try:
                result.update(await self._ibmc_storage_cli())
            except Exception as exc:
                logger.warning("iBMC storage CLI enrichment failed on %s: %s", self.hostname, exc)

        return result

    async def _network(self, sid: str) -> dict:
        # Huawei iBMC exposes only EthernetInterfaces (no NetworkInterfaces);
        # HP/Dell expose both. Follow whichever the System object advertises.
        sys = await self._system(sid)
        uri = (
            (sys.get("NetworkInterfaces") or {}).get("@odata.id")
            or (sys.get("EthernetInterfaces") or {}).get("@odata.id")
        )
        if not uri:
            return {"adapters": []}
        try:
            col = await self._get(uri)
            adapters = []
            for n in await self._members(col):
                adapters.append({
                    "id":     n.get("Id"),
                    "name":   n.get("Name"),
                    "mac":    n.get("PermanentMACAddress") or n.get("MACAddress"),
                    "speed":  n.get("SpeedMbps"),
                    "health": n.get("Status", {}).get("Health"),
                    "link":   n.get("LinkStatus"), # <-- Add this line
                })
            return {"adapters": adapters}
        except Exception as e:
            return {"error": str(e)}

    async def _power(self) -> dict:
        try:
            chassis = await self._get("/redfish/v1/Chassis/1/Power")
        except Exception as e:
            return {"error": str(e)}

        supplies = []
        for p in chassis.get("PowerSupplies", []):
            # 1. Try standard modern Redfish
            watts = p.get("LastPowerOutputWatts")
            
            # 2. Try older Redfish standard (common on iBMC)
            if watts is None:
                watts = p.get("PowerOutputWatts")
            
            # 3. Try Huawei OEM custom extensions
            if watts is None:
                oem = p.get("Oem", {})
                if isinstance(oem, dict):
                    huawei_oem = oem.get("Huawei", {})
                    if isinstance(huawei_oem, dict):
                        watts = huawei_oem.get("PowerOutputWatts")

            supplies.append({
                "name":                p.get("Name"),
                "model":               p.get("Model"),
                "manufacturer":        p.get("Manufacturer"),
                "powerSupplyType":     p.get("PowerSupplyType"),
                "firmwareVersion":     p.get("FirmwareVersion"),
                "lineInputVoltage":    p.get("LineInputVoltage"),
                "serial":              p.get("SerialNumber"),
                "lastOutputWatts":     watts,
                "capacityWatts":       p.get("PowerCapacityWatts"),
                "health":              p.get("Status", {}).get("Health"),
                "state":               p.get("Status", {}).get("State"),
            })

        # PowerControl[0] is the chassis aggregate per the Redfish spec; take
        # it rather than letting a later (per-domain) controller overwrite it.
        # Tolerate the single-dict shape some BMCs emit instead of a list.
        pc = chassis.get("PowerControl")
        if isinstance(pc, dict):
            pc = [pc]
        consumed = pc[0].get("PowerConsumedWatts") if pc else None

        # Huawei iBMC: Redfish 1.0.2 doesn't populate per-PSU watts. Pull
        # them from the Huawei server MIB instead. Gated on Manufacturer to
        # avoid SNMP timeouts on iLO / iDRAC. Relies on `_status` having
        # already populated `_system_cache`; the poller's fetch order
        # (status → ... → power) guarantees that.
        sys_cache = self._system_cache or {}
        if (sys_cache.get("Manufacturer") or "").lower().startswith("huawei"):
            await self._huawei_enrich_power(supplies)

        return {"supplies": supplies, "consumedWatts": consumed}

    async def _sensors(self) -> dict:
        try:
            thermal = await self._get("/redfish/v1/Chassis/1/Thermal")
        except Exception as e:
            return {"error": str(e)}

        temps = []
        for t in thermal.get("Temperatures", []):
            # Must be enabled
            if t.get("Status", {}).get("State") != "Enabled":
                continue
            
            # Some firmware returns ReadingCelsius as a JSON string ("33.0");
            # coerce before comparing so a string value doesn't TypeError the
            # whole sensors fetch.
            celsius = _to_float(t.get("ReadingCelsius"))

            # Sanity check: Filter out iBMC junk values (-59, -60, 0)
            # that indicate an unpopulated socket or powered-off state
            if celsius is None or celsius <= 0:
                continue

            temps.append({
                "name":        t.get("Name"),
                "celsius":     celsius,
                "fatalLimit":  t.get("UpperThresholdFatal"),
                "health":      t.get("Status", {}).get("Health"),
            })

        fans = [
            {
                "name":    f.get("Name"),
                "reading": f.get("Reading"),
                "units":   f.get("ReadingUnits", "RPM"),
                "health":  f.get("Status", {}).get("Health"),
            }
            for f in thermal.get("Fans", [])
            if f.get("Status", {}).get("State") == "Enabled"
        ]

        return {"temperatures": temps, "fans": fans}

    # ── iBMC CLI (SSH) ────────────────────────────────────────────────────────
    #
    # Everything in this section exists because iBMC's Redfish 1.0.2 has no
    # thermal-control action at all. The `ipmcget`/`ipmcset` shell is the only
    # way to read or set fan mode and duty on a 5288 V3 - and, once you are in
    # there anyway, the UID LED, the boot override and the logs come free.

    # The shell has no metacharacter handling to abuse, but an API key can post
    # an arbitrary `command` straight to execute_action, so the console refuses
    # anything that could start a second command line - and anything that isn't
    # one of the two config verbs.
    _IBMC_CLI_VERBS = ("ipmcget", "ipmcset")
    _IBMC_CLI_BANNED_RE = re.compile(r"[;&|`$<>\\\n\r]")

    # Documented ceiling for `ipmcset -d fanmode -v 1 <timeout>`. Note that 0
    # does NOT mean "no timeout" in the usual sense - iBMC resolves it to
    # UINT32_MAX (~136 years), which is how a manual setting is made permanent.
    _IBMC_FAN_TIMEOUT_MAX = 100_000_000

    # `ipmcset -d bootdevice -v ?` on 5288 V3. The gaps are the firmware's, not
    # ours - 3 and 4 are not offered - so the set is a whitelist, not a range.
    _IBMC_BOOT_OPTIONS = {
        "0":   "No override",
        "1":   "Force PXE",
        "2":   "Force boot from the default hard drive",
        "5":   "Force boot from the default CD/DVD",
        "6":   "Force boot into BIOS setup",
        "0xF": "Force boot from floppy / primary removable media",
    }

    # The Logs tab. Fetched on demand rather than polled: these grow without
    # bound and nothing in the UI reacts to them, so paying an SSH session per
    # minute for them would be waste.
    _IBMC_LOGS = {
        "healthevents": "ipmcget -d healthevents",
        "sel":          "ipmcget -d sel",
        "operatelog":   "ipmcget -d operatelog",
    }

    # The `config` cache key, and the read-back after any setter. One session
    # covers all three, so a write and its confirmation cost one handshake.
    _IBMC_CONFIG_READS = (
        ("fan",        "ipmcget -d faninfo",    _parse_faninfo),
        ("leds",       "ipmcget -d ledinfo",    _parse_ledinfo),
        ("bootDevice", "ipmcget -d bootdevice", _parse_bootdevice),
        ("shutdownTimeout", "ipmcget -d shutdowntimeout", _parse_shutdown_timeout),
    )

    def _ibmc_cli_enabled(self) -> bool:
        """The CLI is on by default (iBMC ships with SSH enabled). The opt-out
        exists so a BMC with SSH switched off doesn't pay a connect timeout on
        every poll for a cache key nothing can render."""
        v = self.credentials.get("ibmc_cli", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off")
        return True if v is None else bool(v)

    def _ibmc_ssh_port(self) -> int:
        try:
            return int(self.credentials.get("ssh_port") or 22)
        except (TypeError, ValueError):
            return 22

    async def _ibmc_cli(self, commands: list[str], read_timeout: int = 20) -> list[dict]:
        """Run commands in one iBMC shell session, one result dict per command.
        Always returns len(commands) entries so positional callers stay aligned
        on failure - same contract as DLinkAdapter._cli_many."""
        if not commands:
            return []
        host = self.hostname
        port = self._ibmc_ssh_port()
        user = self.credentials.get("ssh_username") or self.username
        pw   = self.credentials.get("ssh_password") or self.password

        def _do() -> list[dict]:
            import paramiko

            client = None
            try:
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                client.connect(
                    host, port=port, username=user, password=pw,
                    timeout=8, banner_timeout=15, auth_timeout=15,
                    look_for_keys=False, allow_agent=False,
                )
                # iBMC is an interactive restricted shell - exec_command is not
                # available on it, so drive a PTY the way we do the D-Link.
                channel = client.invoke_shell(term="vt100", width=200, height=2000)
                # Wait for the shell to present its first prompt before typing
                # anything. This firmware can take seconds to get there, and a
                # command sent in the meantime is echoed by the tty but QUEUED,
                # unexecuted - so every read came back holding the echo and nothing
                # else, and the fourth read showed the shell finally getting round to
                # the first command. require_prompt is essential here: without it this
                # read returns the moment the banner goes quiet, which is before the
                # prompt exists, and the whole session then degrades to the silence
                # rule it is meant to replace.
                primed = read_until_prompt(channel, _IBMC_PROMPT_END_RE, timeout=15,
                                           quiet_ms=1500, require_prompt=True)
                seen = bool(_IBMC_PROMPT_END_RE.search(primed[-256:]))
                if not seen:
                    # Nudge it once - some firmwares want a newline to draw the
                    # prompt - then take whatever comes back.
                    channel.send("\n")
                    primed += read_until_prompt(channel, _IBMC_PROMPT_END_RE,
                                                timeout=8, quiet_ms=1500)
                    seen = bool(_IBMC_PROMPT_END_RE.search(primed[-256:]))
                if not seen:
                    logger.warning(
                        "iBMC %s: never saw the shell prompt (got %r). Falling back to "
                        "a silence-based read, which can truncate a slow reply.",
                        host, primed[-120:])

                out: list[dict] = []
                for cmd in commands:
                    channel.send(cmd + "\n")
                    raw = read_until_prompt(channel, _IBMC_PROMPT_END_RE,
                                            timeout=read_timeout, quiet_ms=700,
                                            require_prompt=seen)
                    # A long log can stop at a pager instead of the prompt.
                    # Feed it spaces until it runs out - bounded, so a prompt we
                    # don't recognise can't spin here.
                    for _ in range(_IBMC_PAGER_MAX):
                        if not _IBMC_PAGER_RE.search(raw[-200:]):
                            break
                        channel.send(" ")
                        raw += read_until_prompt(channel, _IBMC_PROMPT_END_RE,
                                                 timeout=read_timeout, quiet_ms=700,
                                                 require_prompt=seen)
                    out.append({
                        "ok": True,
                        "command": cmd,
                        "output": _strip_cli_noise(raw, cmd),
                        "raw": raw,
                    })
                return out
            except Exception as exc:
                logger.warning(
                    "iBMC SSH session to %s:%s failed: %s: %s",
                    host, port, type(exc).__name__, exc,
                )
                return [{"error": f"{type(exc).__name__}: {exc}"}] * len(commands)
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _do)

    def _ibmc_parse_config(self, outputs: list[dict]) -> dict:
        """Turn the _IBMC_CONFIG_READS captures into the `config` payload. A
        single failed read leaves its own field null rather than sinking the
        whole key - `bootdevice` is the least important of the three and is the
        most likely to differ between firmware revisions."""
        cfg: dict = {"cliAvailable": True}
        for (field, _cmd, parse), r in zip(self._IBMC_CONFIG_READS, outputs):
            if r.get("error"):
                cfg[field] = None
                continue
            cfg[field] = parse(r.get("output", ""))
        cfg["uid"] = _uid_led(cfg.get("leds") or [])
        return cfg

    async def _ibmc_config(self) -> dict:
        """The `config` cache key: fan state, LEDs and boot override as the BMC
        currently has them."""
        cmds = [c for _f, c, _p in self._IBMC_CONFIG_READS]
        results = await self._ibmc_cli(cmds)
        first = results[0] if results else {"error": "No result from the iBMC CLI"}
        # Every command in one session shares one connection, so a failure on
        # the first is a failure of the session, not of that command.
        if first.get("error"):
            return {"cliAvailable": False, "error": first["error"]}

        cfg = self._ibmc_parse_config(results)
        # Every field null while the session itself succeeded means the replies
        # were not captured - a read that gave up before the BMC started
        # answering, or a prompt we no longer recognise. Say so with the raw
        # captures attached; diagnosing this from the UI alone cost an evening.
        if cfg.get("fan", {}).get("mode") is None and not cfg.get("uid"):
            logger.warning(
                "iBMC %s: CLI session succeeded but nothing parsed. Raw captures: %s",
                self.hostname,
                [(r.get("command"), (r.get("raw") or "")[:200]) for r in results],
            )
        return cfg

    async def _ibmc_apply(self, *commands: str) -> dict:
        """Run setters and read the whole config back in the same session.

        The read-back is not decoration: the fan level does not reliably
        survive a mode change, so the UI has to show what the BMC ended up with
        rather than what we asked for. The config is returned even when a
        setter failed, so the panel stays truthful next to the error."""
        reads = [c for _f, c, _p in self._IBMC_CONFIG_READS]
        results = await self._ibmc_cli([*commands, *reads])

        failure = None
        for cmd, r in zip(commands, results):
            if r.get("error"):
                return {"error": r["error"]}
            err = _ibmc_set_failed(r.get("output", ""))
            if err and failure is None:
                failure = {"error": err, "command": cmd}

        config = self._ibmc_parse_config(results[len(commands):])
        if failure:
            return {**failure, "config": config}
        return {"ok": True, "config": config}

    # ── fan ───────────────────────────────────────────────────────────────────

    async def _ibmc_fan_mode(self, action: dict) -> dict:
        mode = str(action.get("mode", "")).strip().lower()
        if mode == "auto":
            return await self._ibmc_apply("ipmcset -d fanmode -v 0")
        if mode != "manual":
            return {"error": "Unsupported fan mode: expected 'auto' or 'manual'"}

        # Manual mode runs a deadman timer and the fans snap back to auto when
        # it expires. Omitting the argument means 30 seconds, so we always send
        # one explicitly - the caller's 0 is the permanent form.
        try:
            timeout = int(action.get("timeout", 0))
        except (TypeError, ValueError):
            return {"error": "The fan timeout must be a whole number of seconds"}
        if not 0 <= timeout <= self._IBMC_FAN_TIMEOUT_MAX:
            return {"error": f"The fan timeout must be between 0 and {self._IBMC_FAN_TIMEOUT_MAX} seconds"}

        cmds = [f"ipmcset -d fanmode -v 1 {timeout}"]
        # Setting the mode can clear the level, and setting the level does not
        # restart the deadman timer - so send both in one session rather than
        # making two round trips and a visible flicker.
        if action.get("level") is not None:
            level = self._ibmc_fan_level_arg(action.get("level"))
            if isinstance(level, dict):
                return level
            cmds.append(f"ipmcset -d fanlevel -v {level}")
        return await self._ibmc_apply(*cmds)

    def _ibmc_fan_level_arg(self, raw) -> int | dict:
        """Validate a duty percentage; returns an error dict on bad input."""
        try:
            level = int(raw)
        except (TypeError, ValueError):
            return {"error": "The fan level must be a whole percentage"}
        if not 0 <= level <= 100:
            return {"error": "The fan level must be between 0 and 100"}
        return level

    async def _ibmc_fan_level(self, action: dict) -> dict:
        level = self._ibmc_fan_level_arg(action.get("level"))
        if isinstance(level, dict):
            return level
        return await self._ibmc_apply(f"ipmcset -d fanlevel -v {level}")

    # ── chassis ───────────────────────────────────────────────────────────────

    async def _ibmc_identify(self, action: dict) -> dict:
        """`ipmcset -d identify -v <0-255 | force>`. 0 turns the UID LED off;
        `force` leaves it on with no timer."""
        raw = action.get("value")
        if isinstance(raw, str) and raw.strip().lower() == "force":
            arg = "force"
        else:
            try:
                seconds = int(raw)
            except (TypeError, ValueError):
                return {"error": "The identify duration must be a whole number of seconds, or 'force'"}
            if not 0 <= seconds <= 255:
                return {"error": "The identify duration must be between 0 and 255 seconds"}
            arg = str(seconds)
        return await self._ibmc_apply(f"ipmcset -d identify -v {arg}")

    async def _ibmc_boot_device(self, action: dict) -> dict:
        """`ipmcset -d bootdevice -v <option>`. The option set is a whitelist -
        the firmware offers 0/1/2/5/6/0xF and nothing in between."""
        raw = str(action.get("option", "")).strip()
        option = next((k for k in self._IBMC_BOOT_OPTIONS if k.lower() == raw.lower()), None)
        if option is None:
            return {"error": f"Unsupported boot device option: {raw!r}"}
        return await self._ibmc_apply(f"ipmcset -d bootdevice -v {option}")

    # `ipmcset -d shutdowntimeout -v <time>`: 0 disables the timeout entirely,
    # anything else enables it and must land in this range.
    _IBMC_SHUTDOWN_MIN = 10
    _IBMC_SHUTDOWN_MAX = 6000

    async def _ibmc_shutdown_timeout(self, action: dict) -> dict:
        """How long the BMC waits for a graceful shutdown before forcing the
        power off. Relevant to the UPS outage plan: a `graceful_shutdown` rule
        assumes the OS actually gets there."""
        try:
            seconds = int(action.get("seconds"))
        except (TypeError, ValueError):
            return {"error": "The shutdown timeout must be a whole number of seconds"}
        if seconds != 0 and not self._IBMC_SHUTDOWN_MIN <= seconds <= self._IBMC_SHUTDOWN_MAX:
            return {"error": f"The shutdown timeout must be 0 (off) or between "
                             f"{self._IBMC_SHUTDOWN_MIN} and {self._IBMC_SHUTDOWN_MAX} seconds"}
        return await self._ibmc_apply(f"ipmcset -d shutdowntimeout -v {seconds}")

    # ── storage ───────────────────────────────────────────────────────────────

    async def _ibmc_storage_cli(self) -> dict:
        """RAID controllers and physical drives from the CLI.

        `raid -v all` and controller 0's drives go in one session, because one
        controller is the overwhelmingly common case and that keeps the poll to
        a single handshake; a second controller costs a second session."""
        outs = await self._ibmc_cli(
            ["ipmcget -d raid -v all", "ipmcget -d pdinfo -v 0 all"], read_timeout=45)
        if outs[0].get("error"):
            return {}
        ctrls = _parse_raidinfo(outs[0].get("output", ""))
        if not ctrls:
            return {}

        drives: list[dict] = []

        def _take(controller_index: int, res: dict) -> None:
            if res.get("error"):
                return
            for d in _parse_pdinfo(res.get("output", "")):
                d["controller"] = controller_index
                drives.append(d)

        _take(ctrls[0]["index"], outs[1])
        if len(ctrls) > 1:
            extra = await self._ibmc_cli(
                [f"ipmcget -d pdinfo -v {c['index']} all" for c in ctrls[1:]], read_timeout=45)
            for c, res in zip(ctrls[1:], extra):
                _take(c["index"], res)

        return {"cliControllers": ctrls, "cliDrives": drives}

    async def _ibmc_locate(self, action: dict) -> dict:
        """`ipmcset -d locate -v <ID> start|stop`. The ID is the drive's
        pdinfo `ID`, not its slot - the two are different numbers and only the
        former is printed."""
        try:
            drive_id = int(action.get("id"))
        except (TypeError, ValueError):
            return {"error": "The drive id must be a whole number"}
        if drive_id < 0:
            return {"error": "The drive id must be a whole number"}
        on = bool(action.get("on", True))
        r = (await self._ibmc_cli([f"ipmcset -d locate -v {drive_id} {'start' if on else 'stop'}"]))[0]
        if r.get("error"):
            return {"error": r["error"]}
        err = _ibmc_set_failed(r.get("output", ""))
        return {"error": err} if err else {"ok": True, "id": drive_id, "locating": on}

    # ── logs ──────────────────────────────────────────────────────────────────

    async def _ibmc_log(self, action: dict) -> dict:
        """Fetch one log verbatim. Kept as raw text on purpose: the three logs
        have three different layouts and any of them can change under a
        firmware update, and a table that silently loses rows to a parser is
        worse than the device's own words."""
        which = str(action.get("log", "healthevents")).strip().lower()
        cmd = self._IBMC_LOGS.get(which)
        if not cmd:
            return {"error": f"Unknown log: {which!r}"}
        r = (await self._ibmc_cli([cmd], read_timeout=45))[0]
        if r.get("error"):
            return {"error": r["error"]}
        # Fall back to the unstripped capture rather than showing an empty box:
        # if the stripper ever over-matches, the user still sees the device's
        # words and can tell us what they were.
        return {"ok": True, "log": which,
                "output": r.get("output") or (r.get("raw") or "").strip()}

    async def _ibmc_sel_clear(self, action: dict) -> dict:
        """`ipmcset -d sel -v clear` empties the SEL. It does NOT retire a
        standing health alarm - those are dynamic state and re-assert within a
        second - so this only makes new events easier to spot."""
        r = (await self._ibmc_cli(["ipmcset -d sel -v clear"]))[0]
        if r.get("error"):
            return {"error": r["error"]}
        err = _ibmc_set_failed(r.get("output", ""))
        return {"error": err} if err else {"ok": True}

    # ── console ───────────────────────────────────────────────────────────────

    async def _ibmc_run_cli(self, action: dict) -> dict:
        """The Config tab's console. Deliberately narrower than D-Link's raw
        `ssh_command` escape hatch: this is a way to try the rest of the iBMC
        config surface, not a shell."""
        cmd = str(action.get("command", "")).strip()
        if not cmd:
            return {"error": "No command given"}
        if self._IBMC_CLI_BANNED_RE.search(cmd):
            return {"error": "That command contains a character that is not allowed here"}
        if cmd.split()[0] not in self._IBMC_CLI_VERBS:
            return {"error": "Only ipmcget and ipmcset commands can be run from here"}
        r = (await self._ibmc_cli([cmd], read_timeout=45))[0]
        if r.get("error"):
            return {"error": r["error"]}
        return {"ok": True, "command": cmd,
                "output": r.get("output") or (r.get("raw") or "").strip()}

    # ── actions ───────────────────────────────────────────────────────────────

    _RESET_TYPES = {
        "power_on":          "On",
        "power_off":         "ForceOff",
        "power_cycle":       "ForceRestart",
        "graceful_shutdown": "GracefulShutdown",
        "graceful_restart":  "GracefulRestart",
    }

    async def execute_action(self, action: dict) -> dict:
        atype = action.get("type")
        if atype in self._RESET_TYPES:
            sid = self.system_id
            try:
                await self._post(
                    f"/redfish/v1/Systems/{sid}/Actions/ComputerSystem.Reset",
                    {"ResetType": self._RESET_TYPES[atype]},
                )
                return {"ok": True}
            except Exception as e:
                return {"error": str(e)}

        if atype == "kvm_launch":
            # Currently only iBMC supports JNLP via this adapter
            return await self.get_ibmc_jnlp()

        # Config-tab actions. Gated on the adapter type rather than on the
        # manufacturer we read at poll time, because an action arrives on a
        # fresh adapter instance with no System object fetched yet.
        if atype in self._IBMC_ACTIONS:
            if self.adapter_type != "ibmc":
                return {"error": f"Unsupported action for this adapter: {atype!r}"}
            if not self._ibmc_cli_enabled():
                return {"error": "The iBMC CLI is turned off for this device"}
            return await self._IBMC_ACTIONS[atype](self, action)

        return {"error": f"Unsupported action: {atype!r}"}

    _IBMC_ACTIONS = {
        "ibmc_fan_mode":    _ibmc_fan_mode,
        "ibmc_fan_level":   _ibmc_fan_level,
        "ibmc_identify":    _ibmc_identify,
        "ibmc_boot_device": _ibmc_boot_device,
        "ibmc_shutdown_timeout": _ibmc_shutdown_timeout,
        "ibmc_locate":      _ibmc_locate,
        "ibmc_log":         _ibmc_log,
        "ibmc_sel_clear":   _ibmc_sel_clear,
        "ibmc_cli":         _ibmc_run_cli,
    }

    async def get_ibmc_jnlp(self) -> dict:
        """
        Robust JNLP fetcher with support for multiple iBMC firmware generations.
        Tries modern Redfish-adjacent login first, falls back to legacy PHP-based login.
        For legacy login, uses a 'hybrid' approach: requests tokens via DirectKVM+IsKvmApp=1
        and injects them into the JNLP template fetched via IsKvmApp=0.
        """
        paths = ["/bmc/pages/remote/kvm.php", "/kvmvmm.asp", "/remoteconsole"]
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/javascript, */*",
            "X-Requested-With": "XMLHttpRequest"
        }

        async with httpx.AsyncClient(verify=False, timeout=15, headers=headers, follow_redirects=True) as client:
            # --- Attempt 1: Modern iBMC Login (/UI/rest/login) ---
            login_url = f"{self.base}/UI/rest/login"
            client.headers.update({"Referer": f"{self.base}/login.html"})

            try:
                r = await client.post(login_url, json={"UserName": self.username, "Password": self.password})
                if r.status_code == 200:
                    csrf_token = r.headers.get("X-CSRF-Token") or r.headers.get("CSRFToken")
                    if not csrf_token:
                        try:
                            data = r.json()
                            csrf_token = data.get("csrfToken") or data.get("token")
                        except Exception as exc:
                            logger.debug("iBMC modern login: CSRF JSON parse failed: %s", exc)

                    if csrf_token:
                        logger.info("iBMC Login successful via modern API")
                        return await self._fetch_jnlp_with_token(client, csrf_token, paths)
            except Exception as e:
                logger.debug(f"Modern iBMC login attempt failed: {e}")

            # --- Attempt 2: Legacy iBMC Login Hybrid (DirectKVM + IsKvmApp=1) ---
            login_url = f"{self.base}/bmc/php/processparameter.php"
            client.headers.update({"Referer": f"{self.base}/index.php"})

            # First hit index to ensure cookies are initialized
            await client.get(f"{self.base}/index.php")

            try:
                # DirectKVM with IsKvmApp=1 returns the actual auth tokens in JSON
                login_payload = {
                    "user_name": self.username,
                    "check_pwd": self.password,
                    "logtype": "0",
                    "func": "DirectKVM",
                    "IsKvmApp": "1"
                }
                r = await client.post(login_url, data=login_payload)
                if r.status_code == 200:
                    resp = r.json()
                    # Extract the authorized tokens
                    tokens = {
                        "vv": str(resp['VerifyValue'][0]),
                        "dk": resp['Decrykey'][0],
                        "pr": str(resp['Privilege'][0])
                    }

                    r_token = await client.post(f"{self.base}/bmc/php/gettoken.php")
                    csrf_token = r_token.text.strip()
                    if csrf_token:
                        logger.info("iBMC Login successful via legacy PHP API (Hybrid DirectKVM)")
                        return await self._fetch_jnlp_with_token(client, csrf_token, paths, inject_tokens=tokens)
            except Exception as e:
                logger.debug(f"Legacy Hybrid DirectKVM attempt failed: {e}")

            # --- Attempt 3: Legacy iBMC Login Fallback (AddSession) ---
            try:
                login_payload["func"] = "AddSession"
                login_payload["IsKvmApp"] = "0"
                r = await client.post(login_url, data=login_payload)
                if r.status_code == 200:
                    r_token = await client.post(f"{self.base}/bmc/php/gettoken.php")
                    csrf_token = r_token.text.strip()
                    if csrf_token:
                        logger.info("iBMC Login successful via legacy PHP API (AddSession)")
                        return await self._fetch_jnlp_with_token(client, csrf_token, paths)
            except Exception as e:
                logger.error(f"Legacy AddSession attempt failed: {e}")

            return {"error": "Authentication failed for all known iBMC login methods."}

    async def _fetch_jnlp_with_token(self, client: httpx.AsyncClient, token: str, paths: list[str], inject_tokens: dict = None) -> dict:
        """Helper to try multiple JNLP paths with a valid CSRF token."""
        client.headers.update({
            "X-CSRF-Token": token,
            "Accept": "application/x-java-jnlp-file, */*",
            "Referer": f"{self.base}/index.html"
        })

        last_err = "No paths attempted"
        for path in paths:
            try:
                r = await client.get(f"{self.base}{path}")
                if r.status_code == 200:
                    content = r.text.strip()
                    if content.startswith("<?xml") or "<jnlp" in content:
                        if inject_tokens:
                            import re
                            vv = inject_tokens["vv"]
                            dk = inject_tokens["dk"]
                            pr = inject_tokens["pr"]
                            content = re.sub(r'name="verifyValue" value="[^"]*"', f'name="verifyValue" value="{vv}"', content)
                            content = re.sub(r'name="mmVerifyValue" value="[^"]*"', f'name="mmVerifyValue" value="{vv}"', content)
                            content = re.sub(r'name="decrykey" value="[^"]*"', f'name="decrykey" value="{dk}"', content)
                            content = re.sub(r'name="privilege" value="[^"]*"', f'name="privilege" value="{pr}"', content)
                        return {"jnlp": content}
                    last_err = f"Path {path} returned HTML instead of JNLP XML."
                else:
                    last_err = f"Path {path} returned HTTP {r.status_code}"
            except Exception as e:
                last_err = str(e)

        return {"error": f"JNLP fetch failed: {last_err}"}