"""File used for discovering Papouch devices on the local network.

Note that it doesn't return instances of the devices but rather their information.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import cast, override

from aiohttp import ClientSession

from . import is_converter_supported, is_device_supported
from .client import PapouchHTTPClient
from .const import UNKNOWN_LOCATION, ConnectionType
from .devices.converters import async_setup_converter_gnome
from .exceptions import DeviceAuthError, DeviceConnectionError

ACTIVE_DISCOVERY_TIMEOUT = 2
MAGIC_PACKET = b"\x00\x00\x00\xf6"
TARGET_PORT = 30718
SEMAPHORE_COUNTER = 5

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiscoveredDevice:
    """Data class for discovered device."""

    ip_address: str
    device_name: str
    location: str


class PapouchDiscoveryProtocol(asyncio.DatagramProtocol):
    """Protocol for broadcasting and receiving Papouch discovery packets."""

    def __init__(self) -> None:
        """Initialize the protocol with the required magic packet and target port."""
        self.magic_packet = MAGIC_PACKET
        self.target_port = TARGET_PORT
        self.discovered_ips: set[str] = set()
        self.transport: asyncio.DatagramTransport | None = None

    @override
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Send the magic broadcast packet when the UDP connection is established."""
        self.transport = cast("asyncio.DatagramTransport", transport)
        self.transport.sendto(self.magic_packet, ("255.255.255.255", self.target_port))

    @override
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Process incoming replies from Papouch devices."""
        ip_address = addr[0]
        self.discovered_ips.add(ip_address)


async def _get_device_info(
    session: ClientSession, ip_address: str, connection_type: ConnectionType
) -> DiscoveredDevice | None:
    """Return DiscoveredDevice.

    If it is an unsupported device the function returns None.
    """

    client = PapouchHTTPClient(ip_address, session)

    try:
        device_name, device_location = await client.get_device_info()
    except (DeviceConnectionError, DeviceAuthError) as err:
        _LOGGER.debug("Could not get device info from %s: %s", ip_address, err)
        if connection_type == ConnectionType.NETWORK_HUB:
            _LOGGER.debug("Trying to connect GNOME")
            if converter := await async_setup_converter_gnome(client):
                return DiscoveredDevice(
                    ip_address, converter.conf.name, converter.conf.location
                )

        return None

    if device_name is None or device_location is None:
        return None

    if connection_type == ConnectionType.NETWORK:
        if not is_device_supported(device_name, ConnectionType.NETWORK):
            return None
    elif connection_type == ConnectionType.NETWORK_HUB and not is_converter_supported(
        device_name
    ):
        return None

    if device_location == "":
        device_location = UNKNOWN_LOCATION

    return DiscoveredDevice(ip_address, device_name, device_location)


async def async_discover_papouch_devices(
    session: ClientSession, connection_type: ConnectionType = ConnectionType.NETWORK
) -> list[DiscoveredDevice]:
    """Broadcast discovery request and return a dictionary of discovered devices.

    Creates semaphore preventing network congestion and fail-safe timeout that
    will destroy the session afterwards.

    Return list of DiscoveredDevice
    """

    loop = asyncio.get_running_loop()

    transport, protocol = await loop.create_datagram_endpoint(
        PapouchDiscoveryProtocol,
        local_addr=("0.0.0.0", 0),
        allow_broadcast=True,
    )

    await asyncio.sleep(ACTIVE_DISCOVERY_TIMEOUT)
    transport.close()

    raw_ips = list(protocol.discovered_ips)
    semaphore = asyncio.Semaphore(SEMAPHORE_COUNTER)

    async def _safe_check(ip: str) -> DiscoveredDevice | None:
        async with semaphore:
            try:
                async with asyncio.timeout(ACTIVE_DISCOVERY_TIMEOUT):
                    device = await _get_device_info(session, ip, connection_type)
                    return device
            except TimeoutError:
                return None

    results = await asyncio.gather(*[_safe_check(ip) for ip in raw_ips])
    return [device for device in results if device is not None]
