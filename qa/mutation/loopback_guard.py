"""Loaded via sitecustomize in the offline audit's Python subprocesses."""

import ipaddress
import socket
import sys


def check(event, args):
    if event not in {'socket.connect', 'socket.sendto', 'socket.getaddrinfo',
                     'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'}:
        return
    endpoint = args[-1] if event in {'socket.connect', 'socket.sendto'} else args[0]
    if isinstance(endpoint, tuple):
        endpoint = endpoint[0]
    elif event in {'socket.connect', 'socket.sendto'} and args[0].family == socket.AF_UNIX:
        return
    if endpoint is None or endpoint in {'localhost', 'localhost.'}:
        return
    try:
        if ipaddress.ip_address(endpoint).is_loopback:
            return
    except ValueError:
        pass
    raise PermissionError('Business mutation audit blocks non-loopback Python networking')


sys.addaudithook(check)
