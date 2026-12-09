"""This file is used for defining Hubs."""

import asyncio
import logging
from abc import ABC
from typing import Any, override

import aiohttp
from pap_spinel import SpinelTransportError, TcpTransport

from .client import PapouchHTTPClient, PapouchSerialClient
from .const import SERIAL_BROADCAST_ADDRESS, ConnectionType
from .devices import (
    PapouchNetworkDevice,
    PapouchSerialDevice,
    create_network_device,
    create_serial_device,
)
from .devices.base import PapouchDevice
from .discovery import async_discover_papouch_devices
from .exceptions import DeviceConnectionError, DeviceError, DeviceLogicError
from .utils import assign_next_available_address, get_device_details

_LOGGER = logging.getLogger(__name__)


class Hub[DeviceT: PapouchDevice[Any]](ABC):
    """Base class for Hub"""

    def __init__(self) -> None:
        """Construct base hub."""
        self._devices: list[DeviceT] = []

    def __len__(self) -> int:
        return len(self._devices)

    def __contains__(self, device: DeviceT) -> bool:
        return device in self._devices

    def __iter__(self):
        return iter(self._devices)

    @property
    def devices(self) -> list[DeviceT]:
        """Return devices of the hub."""
        return self._devices

    async def add_device(self, device: DeviceT) -> DeviceT:
        """
        Add an already existing device instance to the hub.

        Return None if the device is already in the bus.
        """

        if device not in self.devices:
            self._devices.append(device)
        else:
            _LOGGER.info("Device: %s is already in the hub", device.conf.context)
        return device

    async def remove_device(self, device: DeviceT) -> None:
        """Remove the device from the hub.

        In case of missing also return None.
        """
        try:
            self._devices.remove(device)
        except ValueError:
            _LOGGER.info(
                "Device with identifier %s is not in the hub", device.conf.identifier
            )

    async def remove_all_devices(self) -> None:
        """Remove all the devices in the hub."""

        self.devices.clear()

    async def get_fresh_data(self) -> dict:
        """
        Get fresh data from all registered devices, where keys are their names.

        Note that there could be devices that are registered and could be pinged
        but they can't return their fresh data.
        """

        if not self.devices:
            return {}

        tasks = [device.get_fresh_data() for device in self.devices]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        fresh_data = {}

        for device, data in zip(self.devices, results):
            if isinstance(data, DeviceError):
                _LOGGER.warning(
                    "Failed to get fresh data from device %s: %s",
                    device.conf.context,
                    data,
                )
                continue

            key = device.conf.identifier
            fresh_data[key] = data

        return fresh_data

    def get_device_by_identifier(self, identifier: str) -> DeviceT | None:
        """
        Find and return a device by its identifier/serial number

        Return None if there is no such device
        """

        for device in self.devices:
            if device.conf.identifier == identifier:
                return device

        _LOGGER.info("Device with identifier %s is not in the hub", identifier)
        return None

    async def check_health(self) -> dict[str, bool]:
        """
        Check if all devices are responding.
        Returns a dictionary mapping device identifiers to True/False.
        """
        if not self.devices:
            return {}

        tasks = [device.ping() for device in self.devices]
        results = await asyncio.gather(*tasks)

        return {
            device.conf.identifier: result
            for device, result in zip(self.devices, results)
        }

    async def restart_all_devices(self) -> None:
        """
        Restart every device that is registered on the bus.

        In case there is device that doesn't provide that functionality
        or the operation itself raises some exception,
        the method will log it and continue.

        Doesn't raise.

        Be careful that every operation after the reset is UB.
        Please wait 4-5 seconds.
        """

        if not self.devices:
            return

        tasks = [device.restart() for device in self.devices]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for device, data in zip(self.devices, results):
            if isinstance(data, Exception):
                _LOGGER.warning(
                    "Failed to restart device %s: %s",
                    device.conf.context,
                    data,
                )
                continue


class SerialHub(Hub[PapouchSerialDevice]):
    """Hub for serial devices."""

    def __init__(self, client: PapouchSerialClient) -> None:
        """Construct serial hub."""

        super().__init__()
        self.client = client

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.client.close()

    @property
    def used_addresses(self) -> list[int]:
        """Return used addresses of the bus."""

        return [device.conf.address for device in self.devices]

    @override
    async def get_fresh_data(self) -> dict:
        """
        Note that this method doesn't use coroutines since the client has the lock.
        """

        fresh_data = {}
        for device in self.devices:
            try:
                fresh_data[device.conf.identifier] = await device.get_fresh_data()
            except DeviceConnectionError:
                _LOGGER.warning("Unable to fetch from '%s'", device.conf.context)

        return fresh_data

    async def create_and_add_device(self, address: int) -> PapouchSerialDevice:
        """Create a new device over serial and add it to the hub.

        Raise DeviceLogicError if the device couldn't be created.

        Return created device.
        """

        if device := await create_serial_device(self.client, address):
            self._devices.append(device)
            return device
        raise DeviceLogicError(f"Unable to create device with address: {address}.")

    async def discover_and_add_single_device(self) -> PapouchSerialDevice | None:
        """Create a new device over serial and add it to the hub.

        Raise DeviceLogicError if the device couldn't be created.

        Raise DeviceConnectionError if there are more devices on the bus (or None).
            - note that it is UB and sometimes it will work sometimes it won't.

        Return discovered device or None if the device is already in the hub.
        """

        try:
            _, _, address = await get_device_details(
                self.client, SERIAL_BROADCAST_ADDRESS
            )
        except DeviceConnectionError as err:
            raise DeviceConnectionError(
                "Unable to discover device. "
                "There are likely multiple devices on the bus."
            ) from err

        if address in self.used_addresses:
            device = self.get_device_by_address(address)
            if device:  # this should always be in the hub
                _LOGGER.info("Device: %s is already in the hub", device.conf.context)
            return None

        return await self.create_and_add_device(address)

    def remove_device_by_address(self, address: int) -> PapouchSerialDevice | None:
        """
        Remove the device from the hub using its address,
        raise DeviceLogicError when missing.

        Return removed device or None if the device is missing.
        """

        for device in self.devices:
            if device.conf.address == address:
                self.devices.remove(device)
                return device

        _LOGGER.info("Device with %s is not in the hub", address)
        return None

    async def create_device_by_serial_number(
        self, serial_number: str
    ) -> PapouchSerialDevice:
        """
        Assign a new address to the device and add it to the hub.

        Return created device.
        """

        new_address, device_name = await assign_next_available_address(
            self.client, self.used_addresses, serial_number
        )

        if new_address and device_name is None:
            raise DeviceLogicError(
                f"Unable to create device with serial number: {serial_number}"
            )

        if new_address is None and device_name is None:
            raise DeviceLogicError(
                f"There is no available free address for: {serial_number}"
            )

        if new_address is None:
            raise DeviceLogicError("Unreachable code.")

        return await self.create_and_add_device(new_address)

    def get_device_by_address(self, address: int) -> PapouchSerialDevice | None:
        """
        Find and return a device by its bus address,

        Return None if the device is not in the bus.
        """

        for device in self.devices:
            if device.conf.address == address:
                return device

        _LOGGER.info("Device with address %s is not in the hub.", address)
        return None


class NetworkHub(Hub[PapouchNetworkDevice]):
    """Hub for network (IP-based) devices."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        """Construct network hub.

        Unlike SerialHub which shares a single connection, NetworkHub uses
        a shared aiohttp.ClientSession to spawn individual HTTP clients per IP.
        """

        super().__init__()
        self.session = session

    @property
    def used_ips(self) -> list[str]:
        """Return IP addresses currently managed by this hub."""
        return [device.api_client.ip_address for device in self.devices]

    async def create_and_add_device(
        self, ip_address: str, password: str = "", web_port: int = 80
    ) -> PapouchNetworkDevice:
        """Create a new device over network and add it to the hub.

        Raise DeviceLogicError if the device couldn't be created.

        Return created device.
        """

        client = PapouchHTTPClient(
            ip_address=ip_address,
            session=self.session,
            password=password,
            web_port=web_port,
        )

        if device := await create_network_device(client):
            self._devices.append(device)
            return device

        raise DeviceLogicError(f"Unable to create network device at IP: {ip_address}.")

    async def discover_and_add_all_devices(self) -> list[PapouchNetworkDevice]:
        """
        Add to the hub all supported devices that are in the network.

        Note that if the device has password or its web port isn't 80,
        this method will ignore this device.

        Return list of added devices.
        """

        supported_devices = await async_discover_papouch_devices(
            self.session, ConnectionType.NETWORK
        )
        available_device_ips = {
            device.ip_address
            for device in supported_devices
            if device.ip_address not in self.used_ips
        }

        tasks = [self.create_and_add_device(ip) for ip in available_device_ips]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        added_devices: list[PapouchNetworkDevice] = []
        for ip, result in zip(available_device_ips, results):
            if isinstance(result, DeviceError):
                _LOGGER.warning(
                    "Failed to auto-add discovered device at %s: %s", ip, result
                )
            elif isinstance(result, BaseException):
                raise result
            else:
                added_devices.append(result)

        return added_devices

    def remove_device_by_ip(self, ip_address: str) -> PapouchNetworkDevice | None:
        """
        Remove the device from the hub using its IP.

        Return removed device or None if missing.
        """

        for device in self.devices:
            if device.api_client.ip_address == ip_address:
                self.devices.remove(device)
                return device

        _LOGGER.info("Device with IP %s is not in the hub", ip_address)
        return None

    def get_device_by_ip(self, ip_address: str) -> PapouchNetworkDevice | None:
        """
        Find and return a device by its IP address,

        Return None if there is no such device.
        """

        for device in self.devices:
            if device.api_client.ip_address == ip_address:
                return device

        _LOGGER.info("Device with IP %s is not in the hub", ip_address)
        return None


class NetworkSpinelHub(Hub[PapouchSerialDevice]):
    """Hub for standalone network devices that use the Spinel protocol over TCP."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.remove_all_devices()

    @property
    def used_ips(self) -> list[str]:
        """Return IP addresses currently managed by this hub."""

        result = []

        for device in self.devices:
            if ip := device.conf.host:
                result.append(ip)
            else:
                # should be unreachable
                raise DeviceLogicError(
                    f"Device: {device.conf.context} has invalid host property."
                )

        return result

    @override
    async def add_device(self, device: PapouchSerialDevice) -> PapouchSerialDevice:
        """Add device to the hub and open its TCP connection.

        Return added device.
        """

        if device in self.devices:
            _LOGGER.info("Device: %s is already in the hub", device.conf.context)
            return device

        try:
            await device.api_client.open()
        except SpinelTransportError as err:
            raise DeviceConnectionError(
                f"Unable to create port for {device.conf.context}"
            ) from err

        self._devices.append(device)
        return device

    async def create_and_add_device(
        self, ip_address: str, port: int = 10001
    ) -> PapouchSerialDevice:
        """
        Open port, create a new Spinel TCP device and add it to the hub.

        Raise DeviceConnectionError if unable to open port.
        Raise DeviceLogicError if unable to create the device.

        Return created device.
        """
        transport = TcpTransport(ip_address, port)
        client = PapouchSerialClient(transport)

        try:
            await client.open()
        except SpinelTransportError as err:
            raise DeviceConnectionError(
                f"Unable to open port for {ip_address} on {port}"
            ) from err

        try:
            device = await create_serial_device(
                client, address=SERIAL_BROADCAST_ADDRESS
            )

            if not device:
                raise DeviceLogicError(
                    f"Unable to create network Spinel device at IP: {ip_address}."
                )

            device.conf.host = ip_address
            self._devices.append(device)
            return device

        except DeviceLogicError, DeviceConnectionError:
            await client.close()
            raise

    async def remove_device(self, device: PapouchSerialDevice) -> None:
        """Remove the device from the hub and close its TCP connection."""

        try:
            self._devices.remove(device)
            await device.api_client.close()
        except DeviceConnectionError as err:
            raise DeviceConnectionError(
                f"Unable to close port for {device.conf.context}"
            ) from err
        except ValueError:
            _LOGGER.info(
                "Device with identifier %s is not in the hub", device.conf.identifier
            )

    @override
    async def remove_all_devices(self) -> None:
        """Remove all devices and close their ports."""

        for device in list(self.devices):
            try:
                await device.api_client.close()
            except DeviceConnectionError as err:
                _LOGGER.warning(
                    "Unable to close port for %s: %s", device.conf.context, err
                )
            finally:
                self._devices.remove(device)
