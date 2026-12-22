"""~/.ssh/config belongs to the user. With real files: what isn't ours stays as it is, to the byte, and a file that
can't be read isn't an empty one.

Run: python3 -m unittest discover -s tests -p "test_users_files.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_devices as fd  # noqa: E402
import frame_setup as fs  # noqa: E402

HOST = b"Host work\n  User me\n"
CONFIGS = {
    "plain": HOST,
    "an accent in Latin-1": b"# caf\xe9\n" + HOST,
    "Windows line ends": HOST.replace(b"\n", b"\r\n"),
    "no newline at the end": HOST[:-1],
    "blank lines and tabs": b"\n\n\t# x\n" + HOST + b"\n\n",
    "characters that only look like line ends": "# a\x0cb\x0bc\x1cd\x85e\u2028f\n".encode() + HOST,
    "a lone carriage return": b"# a\rb\n" + HOST,
    "a byte order mark": b"\xef\xbb\xbf" + HOST,
    "mixed line ends": b"# a\r\n" + HOST,
    "empty": b"",
}
unreadable = unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs a file this user can't read")


@contextlib.contextmanager
def folder():
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d}), \
            mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", say=mock.Mock()):
        yield Path(d) / "config"


class SshConfig(unittest.TestCase):
    # Everything that writes to it: pairing in the wizard, setup in a terminal, a changed address or login, a removed headset.
    WRITERS = {
        "the wizard": lambda config: fs.write_managed_config("frame", "192.0.2.20", 2222, "deck", config_path=config),
        "setup in a terminal": lambda config: fc.write_config("192.0.2.20", 2222, "deck"),
        "a new address": lambda config: fd.rewrite_block("frame", path=config, hostname="192.0.2.20"),
        "a new login": lambda config: fd.rewrite_block("frame", path=config, user="deck", port=2222),
        "a removed headset": lambda config: fd.remove_block("frame", path=config),
    }

    def ours(self, data):
        """(our block, the user's part) of a config."""
        begin, end = (mark("frame").encode() for mark in (fd.begin_mark, fd.end_mark))
        if begin not in data:
            return b"", data
        i, j = data.index(begin), data.index(end) + len(end)
        j += len(data[j:]) - len(data[j:].lstrip(b"\r")) + 1  # and its newline, if there is one
        return data[i:j], data[:i] + data[j:]

    def test_every_byte_of_the_users_stays(self):
        for (what, users), (who, write) in ((c, w) for c in CONFIGS.items() for w in self.WRITERS.items()):
            for place in ("first", "last", "last, without a newline", "none"):
                with self.subTest(what, who=who, our_block=place), folder() as config:
                    block = b"".join(line.encode() + b"\n" for line in fc.config_block("192.0.2.10"))
                    if "last" in place and users and not users.endswith(b"\n"):
                        continue
                    before = {"first": block + users, "last": users + block, "last, without a newline": users + block[:-1], "none": users}[place]
                    config.write_bytes(before)
                    changed = write(config)
                    after = config.read_bytes()
                    self.assertEqual(self.ours(after)[1], users)
                    if "headset" in who or place == "none" and "new" in who:
                        self.assertEqual((after, bool(changed)), (users, place != "none"))
                    else:
                        self.assertIn(b"deck" if who == "a new login" else b"192.0.2.20", self.ours(after)[0])
                        self.assertEqual([b["alias"] for b in fd.parse_blocks(fd.read_config(config))], ["frame"])

    def test_setting_up_and_removing_a_headset_leaves_nothing_behind(self):
        for what, users in CONFIGS.items():
            for who in ("the wizard", "setup in a terminal"):
                with self.subTest(what, who=who), folder() as config:
                    config.write_bytes(users)
                    self.WRITERS[who](config)
                    self.assertNotEqual(config.read_bytes(), users)
                    fd.remove_block("frame", path=config)
                    self.assertEqual(config.read_bytes(), users)

    def test_a_block_with_windows_line_ends_is_still_ours(self):
        for who, write in self.WRITERS.items():
            with self.subTest(who), folder() as config:
                fc.write_config("192.0.2.10")
                config.write_bytes((config.read_bytes() + HOST).replace(b"\n", b"\r\n"))
                write(config)
                self.assertEqual(self.ours(config.read_bytes())[1], HOST.replace(b"\n", b"\r\n"))
                self.assertEqual(config.read_bytes().count(b"\n"), config.read_bytes().count(b"\r\n"))

    @unreadable
    def test_one_that_cant_be_read_isnt_empty(self):
        for who, write in self.WRITERS.items():
            with self.subTest(who), folder() as config:
                config.write_bytes(HOST)
                config.chmod(0)
                with self.assertRaises((OSError, SystemExit)) as raised:
                    write(config)
                self.assertIn("can't be read, so nothing was changed", str(raised.exception))
                config.chmod(0o600)
                self.assertEqual(config.read_bytes(), HOST)
                self.assertEqual([p.name for p in config.parent.iterdir() if "lock" not in p.name], ["config"])

    def refused(self, config, expected):
        """Nothing that writes to it changes anything, and each says why."""
        def files():
            return sorted((p.name, os.readlink(p) if p.is_symlink() else p.read_bytes()) for p in config.parent.iterdir() if "lock" not in p.name)
        start = files()
        for who, write in self.WRITERS.items():
            with self.subTest(who):
                with self.assertRaises((OSError, SystemExit, fs.SetupError)) as raised:
                    write(config)
                self.assertIn(expected, str(raised.exception))
                self.assertEqual(files(), start)

    def test_a_block_that_isnt_clear_is_left_alone(self):
        """What's between marks that don't belong together could be the user's."""
        ours, other = (b"".join(line.replace("frame)", f"{alias})").replace("Host frame", f"Host {alias}").encode() + b"\n" for line in fc.config_block("192.0.2.10"))
                       for alias in ("frame", "frame-2"))
        begin, end = (mark("frame").encode() for mark in (fd.begin_mark, fd.end_mark))
        start = begin + b"\n" + HOST + b"# caf\xe9\n"
        inside = "something else inside"
        for what, text, expected in (
                ("no end", ours.replace(end + b"\n", b"") + HOST, "an incomplete"), ("no beginning", ours.partition(b"\n")[2] + HOST, "an incomplete"),
                ("an end with a space", ours.replace(end, end + b" ") + HOST, "an incomplete"), ("the end first", end + b"\n" + HOST + begin + b"\n", "malformed"),
                ("twice", ours + HOST + ours, "duplicate"), ("twice, once with Windows line ends", ours + HOST + ours.replace(b"\n", b"\r\n"), "duplicate"), ("an old beginning", start + ours, "duplicate"),
                ("an old beginning, then a padded one", start + ours.replace(begin, begin + b" "), inside), ("an indented one", start + ours.replace(begin, b" \t" + begin), inside),
                ("one with a note", start + ours.replace(begin, begin + b" # old"), inside), ("one joined to another line", start + b"# x " + ours, inside),
                ("another headset's block inside", start + other + end + b"\n", inside), ("only another headset's block inside", begin + b"\n" + other + end + b"\n", inside),
                ("another headset's beginning inside", start + other.partition(b"\n")[0] + b"\n" + end + b"\n", inside), ("only the user's host inside", start + end + b"\n", inside),
                ("settings after an old beginning, then one with a note", begin + b"\nServerAliveInterval 5\n" + ours.replace(begin, begin + b" # old"), inside),
                ("a comment after it, then a padded one", begin + b"\n\n# caf\xe9\n" + ours.replace(begin, begin + b" "), inside),
                ("settings after our Host *", ours.replace(end, b"\n  Compression yes\n" + end), inside), ("an end with a note, and settings after it", ours.replace(end, end + b" # old") + b"Compression yes\n" + end + b"\n", inside),
                ("no host inside", begin + b"\nServerAliveInterval 5\n" + end + b"\n", inside), ("our host twice", ours.replace(b"Host *\n", b"Host frame\n"), inside),
                ("another name for our host", ours.replace(b"Host frame\n", b"Host frame work\n"), inside), ("a Match", ours.replace(b"Host *\n", b"match all\n"), inside),
                ("the user's host in other words", ours.replace(b"Host *\n", b"\thOsT=work\n  User me\nHost *\n"), inside), ("in quotes", ours.replace(b"Host *\n", b'Host "work"\n'), inside),
                *((f"our host as {other_way!r}", ours.replace(b"Host frame\n", other_way + b"\n"), inside)
                  for other_way in (b"Host Frame", b"host frame", b"Host=frame", b"Host frame=", b" Host frame", b"Host  frame", b"Host frame ", b'Host "frame"', b'"Host" frame')),
                *((f"our Host * as {other_way!r}", ours.replace(b"Host *\n", other_way + b"\n"), inside) for other_way in (b"host *", b"Host *=", b"Host * work", b"\tHost *", b"Host\t*")),
                *((f"a section that starts with {other_way!r}", ours.replace(b"Host *\n", other_way + b"\n  User me\nHost *\n"), inside)
                  for other_way in (b"=Host work", b"= Match host work", b'= "Host" work', b'Host"work"', b"\xef\xbb\xbfHost work", b"\x0cHost work", b"\x0bHost work", b"match=host work", b"\t=\tHoSt\twork",
                                    b'"Match" all', b"==Host work", b"\xa0Host work", b"Host", b"HOST=work", b"  match all")),
                *((f"a leftover beginning before {other_way!r}", begin + b"\n" + other_way + b"\n  HostName 192.0.2.98\n" + ours.replace(begin, begin + b" # old"), inside)
                  for other_way in (b"=Host work", b"= Match host work")),
                ("somebody's Host Frame", ours.replace(end + b"\n", b"") + b"Host Frame\n  HostName 192.0.2.98\n  User me\n" + end + b"\n", inside),
                ("only somebody's Host Frame", begin + b"\nHost Frame\n  HostName 192.0.2.98\n  User me\nHost *\n" + end + b"\n", inside)):
            with self.subTest(what), folder() as config:
                config.write_bytes(text)
                self.refused(config, f"~/.ssh/config has {expected}")

    def test_marks_that_both_have_a_space_arent_ours(self):
        """As before: a new block goes first, and what's there stays."""
        text = b"".join(line.encode() + b"\n" for line in fc.config_block("192.0.2.10")).replace(b" >>>\n", b" >>> \n").replace(b" <<<\n", b" <<< \n") + HOST
        for who, write in self.WRITERS.items():
            with self.subTest(who), folder() as config:
                config.write_bytes(text)
                write(config)
                self.assertTrue(config.read_bytes().endswith(text))
                self.assertEqual(config.read_bytes() == text, "headset" in who or "new" in who)

    def test_blocks_from_every_release_are_ours(self):
        """v0.4.40 to v0.4.82 wrote these: setup in a terminal and the wizard, and scripts/connect.sh. Also as people change them."""
        app = b"Host frame\n  HostName 192.0.2.10\n%b  User steamos\n  IdentityFile ~/.ssh/id_ed25519_frame\n  IdentityFile ~/.ssh/id_rsa_frame_devkit\n"
        shell = b"Host frame\n  HostName 192.0.2.10\n  User steamos\n  IdentityFile /Users/me/.ssh/id_ed25519_frame\n  IdentityFile /Users/me/.ssh/id_rsa_frame_devkit\n"
        rest = b"  IdentitiesOnly yes\n  ServerAliveInterval 30\n"
        for what, hosts in (("22", app % b"" + rest + b"Host *\n"), ("another port", app % b"  Port 2200\n" + rest + b"Host *\n"), ("connect.sh", shell + rest + b"Host *\n"),
                            ("no Host *", app % b"" + rest), ("people's own settings", b"\n \t\nHost frame\n# mine\n  Compression yes\n  HostKeyAlias x\n\n" + app.partition(b"\n")[2] % b"" + rest + b"Host *\n \n\n")):
            for end in (b"\n", b"\r\n"):
                text = (b"# >>> steam-frame (frame) >>>\n" + hosts + b"# <<< steam-frame (frame) <<<\n" + HOST).replace(b"\n", end)
                for who, write in self.WRITERS.items():
                    with self.subTest(what, end=end, who=who), folder() as config:
                        config.write_bytes(text)
                        self.assertEqual(fc.configured_host(), "192.0.2.10:2200" if "another" in what else "192.0.2.10")
                        write(config)
                        ours, users = self.ours(config.read_bytes())
                        self.assertEqual(users, HOST.replace(b"\n", end))
                        self.assertEqual(ours.count(b"HostName"), 0 if "headset" in who else 1)
                        if who.startswith("a new") and "people" in what:
                            self.assertIn(b"  Compression yes", ours)

    def test_other_lines_that_begin_or_look_like_a_section_are_settings(self):
        settings = (b"  HostKeyAlias x\n  HostbasedAuthentication no\n  HostKeyAlgorithms +ssh-rsa\n  # Host work\n#Match all\n  ProxyCommand ssh host -W %h:%p\n  SetEnv A=host\n  Hostname 192.0.2.10\n"
                    b"  LocalCommand echo match all\n  MatchX y\n  host2 z\n  User host\n")
        for who, write in self.WRITERS.items():
            with self.subTest(who), folder() as config:
                fc.write_config("192.0.2.10")
                config.write_bytes(config.read_bytes().replace(b"Host frame\n", b"Host frame\n" + settings) + HOST)
                write(config)
                ours, users = self.ours(config.read_bytes())
                self.assertEqual(users, HOST)
                if who.startswith("a new"):
                    for line in settings.splitlines(True):
                        self.assertTrue(line in ours or b"192.0.2.10" in line and who == "a new address" or b"User host" in line and who == "a new login", line)

    def test_an_alias_with_capitals(self):
        with folder() as config, mock.patch.multiple(fc, FRAME_ALIAS="Frame-Upstairs", BEGIN=fd.begin_mark("Frame-Upstairs"), END=fd.end_mark("Frame-Upstairs")):
            config.write_bytes(HOST)
            for host in ("192.0.2.10", "192.0.2.22"):
                fc.write_config(host)
                self.assertEqual((fc.configured_host(), config.read_bytes().count(fc.BEGIN.encode())), (host, 1))
            self.assertTrue(fd.rewrite_block("Frame-Upstairs", path=config, hostname="192.0.2.33"))
            self.assertTrue(fs.write_managed_config("Frame-Upstairs", "192.0.2.44", config_path=config))
            self.assertTrue(fd.remove_block("Frame-Upstairs", path=config))
            self.assertEqual(config.read_bytes(), HOST)

    def test_a_long_alias(self):
        """Setup in a terminal takes one that the app doesn't. It finds its own block again."""
        alias = "steam-frame-upstairs-living-room.test-lab.example.tail123456.ts.net"
        with folder() as config, mock.patch.multiple(fc, FRAME_ALIAS=alias, BEGIN=fd.begin_mark(alias), END=fd.end_mark(alias)):
            config.write_bytes(HOST)
            for host, user in (("192.0.2.10", "deck"), ("192.0.2.22", "other")):
                fc.write_config(host, 2222, user)
                self.assertEqual((fc.configured_host(), fc.configured_user(), config.read_bytes().count(fc.BEGIN.encode())), (f"{host}:2222", user, 1))
            self.assertTrue(fd.rewrite_block(alias, path=config, hostname="192.0.2.33"))
            self.assertEqual(fc.configured_host(), "192.0.2.33:2222")
            self.assertTrue(fd.remove_block(alias, path=config))
            self.assertEqual(config.read_bytes(), HOST)

    def test_moving_one_block_never_hands_the_users_host_to_another(self):
        """Pairing frame-2 takes its block out from between frame's marks. What's left there is the user's."""
        with folder() as config:
            inner = b"".join(line.replace("frame)", "frame-2)").replace("Host frame", "Host frame-2").encode() + b"\n" for line in fc.config_block("192.0.2.10"))
            for begin, expected in ((fd.begin_mark("frame"), "something else inside the"), (" " + fd.begin_mark("frame"), "an incomplete")):
                with self.subTest(begin):
                    config.write_bytes(begin.encode() + b"\n" + HOST + inner + fd.end_mark("frame").encode() + b"\n")
                    fs.write_managed_config("frame-2", "192.0.2.20", config_path=config)
                    before = config.read_bytes()
                    self.assertIn(HOST, before)
                    self.refused(config, f"~/.ssh/config has {expected} managed block")

    @unittest.skipIf(os.name == "nt", "needs a symlink")
    def test_a_link_to_a_file_that_isnt_there_is_left_alone(self):
        with folder() as config:
            config.symlink_to(config.parent / "not mounted" / "config")
            self.refused(config, "it's a link to a file that isn't there")

    def test_setup_in_a_terminal_says_so_if_it_becomes_unreadable_meanwhile(self):
        with folder() as config:
            config.write_bytes(HOST)
            real, reads = Path.read_bytes, []

            def read_bytes(path):
                if path == config:
                    reads.append(path)
                    if len(reads) > 1:
                        raise PermissionError(13, "Permission denied")
                return real(path)
            with mock.patch.object(Path, "read_bytes", read_bytes), self.assertRaises(SystemExit) as raised:
                fc.write_config("192.0.2.20")
            self.assertIn("can't be read, so nothing was changed in it (Permission denied). Repair that, then run the setup again.", str(raised.exception))
            self.assertEqual([(p.name, p.read_bytes()) for p in config.parent.iterdir() if "lock" not in p.name], [("config", HOST)])

    def test_without_one_there_is_one_afterwards(self):
        for who in ("the wizard", "setup in a terminal"):
            with self.subTest(who), folder() as config:
                self.WRITERS[who](config)
                self.assertEqual(self.ours(config.read_bytes())[1], b"")

    def test_what_someone_else_writes_meanwhile_stays(self):
        for who, write in self.WRITERS.items():
            with self.subTest(who), folder() as config:
                fc.write_config("192.0.2.10")
                config.write_bytes(config.read_bytes() + HOST)
                private, late = fd.frame_host.make_private, [b"# caf\xe9 added meanwhile\n"]

                def make_private(path, private=private, late=late, config=config):  # our copy is written, and not in place yet
                    if late:
                        config.write_bytes(config.read_bytes() + late.pop())
                    return private(path)
                with mock.patch.object(fd.frame_host, "make_private", side_effect=make_private):
                    write(config)
                self.assertEqual(self.ours(config.read_bytes())[1], HOST + b"# caf\xe9 added meanwhile\n")

    def test_the_original_stays_if_the_swap_fails(self):
        for who, write in self.WRITERS.items():
            for call in ("replace", "make the copy"):
                with self.subTest(who, fails=call), folder() as config:
                    fc.write_config("192.0.2.10")
                    config.write_bytes(config.read_bytes() + HOST)
                    before = config.read_bytes()
                    fails = mock.patch.object(os, "replace", side_effect=OSError("disk full")) if call == "replace" else \
                        mock.patch.object(fd, "config_bytes", side_effect=OSError("disk full"))
                    with fails, self.assertRaises(OSError):
                        write(config)
                    self.assertEqual(config.read_bytes(), before)
                    self.assertEqual([p.name for p in config.parent.iterdir() if "lock" not in p.name], ["config"])


if __name__ == "__main__":
    unittest.main()
