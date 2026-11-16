import socket
import stat

import pytest

from cloakbrowser_bridge.http_socket import http_listeners, unix_listener


def test_listener_is_private_and_removed_after_shutdown(tmp_path):
    path = tmp_path / "mcp.sock"
    with http_listeners("127.0.0.1", 0, str(path)) as listeners:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(path))
        with socket.create_connection(listeners[0].getsockname()):
            pass
    assert not path.exists()


def test_second_listener_cannot_replace_an_active_socket(tmp_path):
    path = tmp_path / "mcp.sock"
    with unix_listener(str(path)):
        inode = path.stat().st_ino
        with pytest.raises(BlockingIOError):
            with unix_listener(str(path)):
                pytest.fail("second owner was admitted")
        assert path.stat().st_ino == inode


def test_stale_socket_recovers_but_files_and_symlinks_are_preserved(tmp_path):
    path = tmp_path / "mcp.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
        stale.bind(str(path))
    with unix_listener(str(path)):
        assert path.is_socket()
    path.write_text("keep me")
    with pytest.raises(RuntimeError, match="non-socket"):
        with unix_listener(str(path)):
            pass
    assert path.read_text() == "keep me"
    link = tmp_path / "link.sock"
    link.symlink_to(path)
    with pytest.raises(RuntimeError, match="non-socket"):
        with unix_listener(str(link)):
            pass
    assert link.is_symlink() and path.read_text() == "keep me"


def test_external_listener_and_replacement_inode_are_preserved(tmp_path):
    path = tmp_path / "mcp.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as external:
        external.bind(str(path))
        external.listen(1)
        with pytest.raises(RuntimeError, match="active listener"):
            with unix_listener(str(path)):
                pass
        assert path.is_socket()
    path.unlink()
    with unix_listener(str(path)):
        path.unlink()
        path.write_text("replacement")
    assert path.read_text() == "replacement"
