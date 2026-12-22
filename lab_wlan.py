"""Windows Native Wi-Fi, adapter addressing and current-user DPAPI."""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import ipaddress
import re
import socket
import struct
import time
import uuid
import winreg
from xml.etree import ElementTree as ET

DWORD, VOID, PTR, REF = w.DWORD, c.c_void_p, c.POINTER, c.byref
wlan = c.WinDLL("wlanapi", use_last_error=True)
iphlp = c.WinDLL("iphlpapi", use_last_error=True)
crypt = c.WinDLL("crypt32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)


def native(dll, name, result, *arguments):
    func = getattr(dll, name)
    func.restype = result
    func.argtypes = arguments
    return func


class Guid(c.Structure):
    _fields_ = [("part1", DWORD), ("part2", w.WORD), ("part3", w.WORD), ("part4", w.BYTE * 8)]

    def __str__(self):
        return "{" + str(uuid.UUID(bytes_le=bytes(self))) + "}"


class Interface(c.Structure):
    _fields_ = [("guid", Guid), ("description", w.WCHAR * 256), ("state", DWORD)]


class Ssid(c.Structure):
    _fields_ = [("length", DWORD), ("data", c.c_ubyte * 32)]

    def text(self):
        return bytes(self.data[:self.length]).decode("utf-8", errors="replace")


class Available(c.Structure):
    _fields_ = [
        ("profile", w.WCHAR * 256), ("ssid", Ssid), ("bss_type", DWORD), ("bssids", DWORD),
        ("connectable", w.BOOL), ("reason", DWORD), ("phy_count", DWORD), ("phys", DWORD * 8),
        ("more_phys", w.BOOL), ("signal", DWORD), ("secure", w.BOOL), ("auth", DWORD),
        ("cipher", DWORD), ("flags", DWORD), ("reserved", DWORD),
    ]


class Association(c.Structure):
    _fields_ = [
        ("ssid", Ssid), ("bss_type", DWORD), ("bssid", w.BYTE * 6), ("phy", DWORD),
        ("phy_index", DWORD), ("signal", DWORD), ("rx", DWORD), ("tx", DWORD),
    ]


class Connection(c.Structure):
    _fields_ = [
        ("state", DWORD), ("mode", DWORD), ("profile", w.WCHAR * 256),
        ("association", Association), ("security", DWORD * 4),
    ]


class ProfileInfo(c.Structure):
    _fields_ = [("name", w.WCHAR * 256), ("flags", DWORD)]


class ConnectParams(c.Structure):
    _fields_ = [
        ("mode", DWORD), ("profile", w.LPCWSTR), ("ssid", VOID),
        ("bssid_list", VOID), ("bss_type", DWORD), ("flags", DWORD),
    ]


class IpRow(c.Structure):
    _fields_ = [
        ("address", DWORD), ("index", DWORD), ("mask", DWORD), ("broadcast", DWORD),
        ("reassembly", DWORD), ("unused", w.WORD), ("kind", w.WORD),
    ]


class Blob(c.Structure):
    _fields_ = [("length", DWORD), ("data", VOID)]


open_handle = native(wlan, "WlanOpenHandle", DWORD, DWORD, VOID, PTR(DWORD), PTR(w.HANDLE))
close_handle = native(wlan, "WlanCloseHandle", DWORD, w.HANDLE, VOID)
free_wlan = native(wlan, "WlanFreeMemory", None, VOID)
enum_interfaces = native(wlan, "WlanEnumInterfaces", DWORD, w.HANDLE, VOID, PTR(VOID))
available_list = native(wlan, "WlanGetAvailableNetworkList", DWORD, w.HANDLE, PTR(Guid), DWORD, VOID, PTR(VOID))
profile_list = native(wlan, "WlanGetProfileList", DWORD, w.HANDLE, PTR(Guid), VOID, PTR(VOID))
scan_wlan = native(wlan, "WlanScan", DWORD, w.HANDLE, PTR(Guid), VOID, VOID, VOID)
query_wlan = native(wlan, "WlanQueryInterface", DWORD, w.HANDLE, PTR(Guid), DWORD, VOID, PTR(DWORD), PTR(VOID), VOID)
set_profile = native(wlan, "WlanSetProfile", DWORD, w.HANDLE, PTR(Guid), DWORD, w.LPCWSTR, w.LPCWSTR, w.BOOL, VOID, PTR(DWORD))
delete_profile = native(wlan, "WlanDeleteProfile", DWORD, w.HANDLE, PTR(Guid), w.LPCWSTR, VOID)
connect_wlan = native(wlan, "WlanConnect", DWORD, w.HANDLE, PTR(Guid), PTR(ConnectParams), VOID)
guid_to_luid = native(iphlp, "ConvertInterfaceGuidToLuid", DWORD, PTR(Guid), PTR(c.c_ulonglong))
luid_to_index = native(iphlp, "ConvertInterfaceLuidToIndex", DWORD, PTR(c.c_ulonglong), PTR(DWORD))
ip_table = native(iphlp, "GetIpAddrTable", DWORD, VOID, PTR(DWORD), w.BOOL)
protect_blob = native(crypt, "CryptProtectData", w.BOOL, PTR(Blob), w.LPCWSTR, VOID, VOID, VOID, DWORD, PTR(Blob))
unprotect_blob = native(crypt, "CryptUnprotectData", w.BOOL, PTR(Blob), VOID, VOID, VOID, VOID, DWORD, PTR(Blob))
local_free = native(kernel, "LocalFree", VOID, VOID)


def dpapi(data, *, decrypt=False):
    buffer = c.create_string_buffer(data)
    source = Blob(len(data), c.cast(buffer, VOID))
    output = Blob()
    function = unprotect_blob if decrypt else protect_blob
    try:
        if not function(REF(source), None, None, None, None, 1, REF(output)):
            raise c.WinError(c.get_last_error())
        return c.string_at(output.data, output.length)
    finally:
        c.memset(buffer, 0, len(buffer))
        if output.data:
            c.memset(output.data, 0, output.length)
            local_free(output.data)


def check(code, action):
    if code:
        raise OSError(code, f"{action} failed ({code})")


def unpack_list(pointer, item_type):
    try:
        count = DWORD.from_address(pointer.value).value
        array = (item_type * count).from_address(pointer.value + 8)
        return [item_type.from_buffer_copy(item) for item in array]
    finally:
        free_wlan(pointer)


def managed(ssid):
    return ssid == "UESTC" or ssid.casefold().startswith("i4ai")


@dataclass(frozen=True)
class Network:
    ssid: str
    profile: str
    signal: int
    aps: int = 1
    auth: int = 0
    cipher: int = 0


class Radio:
    def __init__(self, interface_id=None):
        self.handle = w.HANDLE()
        check(open_handle(2, None, REF(DWORD()), REF(self.handle)), "open WLAN")
        try:
            pointer = VOID()
            check(enum_interfaces(self.handle, None, REF(pointer)), "list adapters")
            interfaces = unpack_list(pointer, Interface)
            if interface_id:
                interfaces = [item for item in interfaces if str(item.guid).lower() == interface_id.lower()]
            if not interfaces:
                raise OSError("Configured Wi-Fi adapter unavailable")
            interface = next((item for item in interfaces if item.state == 1), interfaces[0])
            self.guid = interface.guid
            luid, index = c.c_ulonglong(), DWORD()
            check(guid_to_luid(REF(self.guid), REF(luid)), "adapter LUID")
            check(luid_to_index(REF(luid), REF(index)), "adapter index")
            self.index = index.value
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            close_handle(self.handle, None)
            self.handle = None

    def current(self):
        size, pointer = DWORD(), VOID()
        code = query_wlan(self.handle, REF(self.guid), 7, None, REF(size), REF(pointer), None)
        if code in (5023, 1168):  # Not associated.
            return None
        check(code, "current Wi-Fi")
        try:
            value = c.cast(pointer, PTR(Connection)).contents
            if value.state != 1:
                return None
            association = value.association
            return Network(association.ssid.text(), value.profile, association.signal)
        finally:
            free_wlan(pointer)

    def visible(self, refresh=True):
        if refresh and scan_wlan(self.handle, REF(self.guid), None, None, None) == 0:
            time.sleep(2)
        pointer = VOID()
        check(available_list(self.handle, REF(self.guid), 0, None, REF(pointer)), "visible Wi-Fi")
        result = {}
        for item in unpack_list(pointer, Available):
            name = item.ssid.text()
            if not managed(name) or item.bss_type != 1 or not item.connectable:
                continue
            if name == "UESTC":
                if not item.profile or not item.secure:
                    continue
            elif item.auth not in (7, 9) or not item.secure or (not item.profile and item.cipher not in (4, 9)):
                continue
            network = Network(name, item.profile, item.signal, item.bssids, item.auth, item.cipher)
            old = result.get(name)
            if old is None or (bool(network.profile), network.signal) > (bool(old.profile), old.signal):
                result[name] = network
        return result

    def address(self):
        size = DWORD()
        code = ip_table(None, REF(size), False)
        if code != 122 or not size.value:
            return None
        buffer = c.create_string_buffer(size.value)
        if ip_table(buffer, REF(size), False):
            return None
        rows = (IpRow * DWORD.from_buffer(buffer).value).from_buffer(buffer, 4)
        for row in rows:
            if row.index == self.index and row.address:
                address = ipaddress.IPv4Address(struct.pack("=I", row.address))
                if not address.is_link_local and not address.is_loopback:
                    return str(address)
        return None

    def profile_names(self):
        pointer = VOID()
        check(profile_list(self.handle, REF(self.guid), None, REF(pointer)), "Wi-Fi profiles")
        return {item.name for item in unpack_list(pointer, ProfileInfo)}

    def dns_servers(self):
        path = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces" + "\\" + str(self.guid)
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            for field in ("NameServer", "DhcpNameServer"):
                try:
                    text = winreg.QueryValueEx(key, field)[0]
                except FileNotFoundError:
                    continue
                servers = []
                for word in re.split(r"[,;\s]+", text.strip()):
                    try:
                        servers.append(str(ipaddress.IPv4Address(word)))
                    except ValueError:
                        pass
                if servers:
                    return servers[:2]
        return []

    def install_profile(self, network, key):
        if not network.ssid.casefold().startswith("i4ai") or network.auth not in (7, 9):
            raise ValueError("Not a supported personal lab network")
        profile = "CampusNetAutoLogin - " + network.ssid
        root = ET.Element("WLANProfile", xmlns="http://www.microsoft.com/networking/WLAN/profile/v1")
        ET.SubElement(root, "name").text = profile
        ssid = ET.SubElement(ET.SubElement(root, "SSIDConfig"), "SSID")
        ET.SubElement(ssid, "hex").text = network.ssid.encode("utf-8").hex().upper()
        ET.SubElement(ssid, "name").text = network.ssid
        ET.SubElement(root, "connectionType").text = "ESS"
        ET.SubElement(root, "connectionMode").text = "manual"
        security = ET.SubElement(ET.SubElement(root, "MSM"), "security")
        auth = ET.SubElement(security, "authEncryption")
        ET.SubElement(auth, "authentication").text = "WPA3SAE" if network.auth == 9 else "WPA2PSK"
        ET.SubElement(auth, "encryption").text = "GCMP256" if network.cipher == 9 else "AES"
        ET.SubElement(auth, "useOneX").text = "false"
        shared = ET.SubElement(security, "sharedKey")
        ET.SubElement(shared, "keyType").text = "passPhrase"
        ET.SubElement(shared, "protected").text = "false"
        ET.SubElement(shared, "keyMaterial").text = key
        reason = DWORD()
        code = set_profile(self.handle, REF(self.guid), 2, ET.tostring(root, encoding="unicode"), None, False, None, REF(reason))
        check(code, f"create Wi-Fi profile (reason {reason.value})")
        return profile

    def connect(self, ssid, profile, timeout=16):
        params = ConnectParams(0, profile, None, None, 1, 0)
        check(connect_wlan(self.handle, REF(self.guid), REF(params), None), "connect Wi-Fi")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = self.current()
            if current and current.ssid == ssid and self.address():
                time.sleep(1.5)  # Let DHCP and the new route settle after association.
                current = self.current()
                if current and current.ssid == ssid and self.address():
                    return current
            time.sleep(0.4)
        raise TimeoutError("Wi-Fi association or IPv4 timed out")

    def forget_owned(self, name):
        if name.startswith("CampusNetAutoLogin - ") and name.split(" - ", 1)[1].casefold().startswith("i4ai"):
            code = delete_profile(self.handle, REF(self.guid), name, None)
            if code != 1168:
                check(code, "remove application Wi-Fi profile")
