"""
docker-py 7.0.0 cannot talk to a unix socket with requests >= 2.32
("Not supported URL scheme http+docker"). Every agent image hit it: log reads were
empty and remediation silently fell back to simulation. Guard the pinned combo.
"""

import docker
import pytest
import requests


def test_docker_sdk_can_address_a_unix_socket_with_installed_requests():
    client = docker.APIClient(base_url="unix:///tmp/aether-guard-no-such.sock", version="1.41")
    # A missing socket must surface as a connection failure, not an InvalidURL
    # from the http+docker adapter mismatch.
    with pytest.raises(requests.exceptions.ConnectionError):
        client.ping()
