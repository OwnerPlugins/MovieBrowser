# -*- coding: utf-8 -*-
# Movie Browser - online updater (GitHub: OwnerPlugins/MovieBrowser)
from __future__ import print_function

import ssl
import tarfile
from os import makedirs, remove, rename
from os.path import dirname, exists, isdir, join
from re import M, findall, search
from shutil import copyfileobj, rmtree
from tempfile import mkdtemp
from threading import Thread
from time import time

try:
    from urllib.request import urlopen, Request
except ImportError:
    from urllib2 import urlopen, Request

from twisted.internet import reactor
from Components.config import config, configfile
from Screens.MessageBox import MessageBox
from Screens.Standby import TryQuitMainloop

from . import _

PLUGIN_DIR = dirname(__file__)
INSTALLER_URL = "https://raw.githubusercontent.com/OwnerPlugins/MovieBrowser/main/installer.sh"
ARCHIVE_URL = "https://github.com/OwnerPlugins/MovieBrowser/archive/refs/heads/main.tar.gz"
ARCHIVE_DIR = "/usr/lib/enigma2/python/Plugins/Extensions/MovieBrowser/"

# user data: an update never touches these folders
KEEP = ("db/", "log/")
# the automatic question is shown only over one of these screens
MAIN_SCREENS = (
    "movieBrowserMetrix",
    "movieBrowserBackdrop",
    "movieBrowserPosterwall")
DAY = 86400


def _open(url, timeout=20):
    req = Request(url, headers={"User-Agent": "MovieBrowser-Updater"})
    try:
        return urlopen(req, timeout=timeout)
    except Exception:
        # old images without valid certificates
        ctx = ssl._create_unverified_context()
        return urlopen(req, timeout=timeout, context=ctx)


def versionTuple(version):
    parts = [int(p) for p in findall(r"\d+", str(version))]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def parseInstaller(text):
    """Return (version, changelog) written at the top of installer.sh"""
    ver = search(r"^version=['\"]?([0-9][0-9.]*)", text, M)
    if not ver:
        raise Exception("version not found in installer.sh")
    log = search(r"^changelog=(['\"])(.*?)\1\s*$", text, M)
    changelog = log.group(2).replace("\\n", "\n").strip() if log else ""
    return ver.group(1), changelog


def getRemote():
    return parseInstaller(
        _open(INSTALLER_URL).read().decode("utf-8", "ignore"))


def installArchive(path, target=PLUGIN_DIR):
    """Unpack the plugin folder of the GitHub archive over the installed one"""
    count = 0
    tar = tarfile.open(path, "r:gz")
    try:
        files = []
        for member in tar.getmembers():
            # MovieBrowser-main/usr/lib/.../MovieBrowser/<rel>
            pos = member.name.find(ARCHIVE_DIR)
            if pos < 0 or not member.isfile():
                continue
            rel = member.name[pos + len(ARCHIVE_DIR):]
            if not rel or ".." in rel.split("/"):
                continue
            files.append((rel, member))
        names = [rel for rel, member in files]
        if "plugin.py" not in names or "__init__.py" not in names:
            raise Exception("plugin files not found in the archive")
        for rel, member in files:
            dest = join(target, rel)
            if rel.startswith(KEEP) and exists(dest):
                continue
            folder = dirname(dest)
            if not isdir(folder):
                makedirs(folder)
            # write beside, then replace: never a half written file
            temp = dest + ".new"
            source = tar.extractfile(member)
            with open(temp, "wb") as out:
                copyfileobj(source, out)
            rename(temp, dest)
            if dest.endswith(".py") and exists(dest + "c"):
                remove(dest + "c")
            count += 1
    finally:
        tar.close()
    return count


class PluginUpdater(object):
    # mode 'ask'  = started by the user: every result is shown
    #      'open' = plugin opened: silent, a question only for a new version
    def __init__(self, session, current_version, mode='ask'):
        self.session = session
        self.current = current_version
        self.mode = mode
        self.remote = None
        self.changelog = ""
        self.tries = 0

    def start(self):
        if self.mode == 'open' and not self._due():
            return
        thread = Thread(target=self._check)
        thread.daemon = True
        thread.start()

    def _due(self):
        """Automatic check: at most once a day, only if enabled"""
        if not config.plugins.moviebrowser.updatecheck.value:
            return False
        passed = int(time()) - config.plugins.moviebrowser.lastcheck.value
        return passed < 0 or passed >= DAY

    def _mark(self):
        config.plugins.moviebrowser.lastcheck.value = int(time())
        config.plugins.moviebrowser.lastcheck.save()
        configfile.save()

    # ---- version check (thread) ----
    def _check(self):
        remote, changelog, err = None, "", None
        try:
            remote, changelog = getRemote()
        except Exception as e:
            err = str(e)
        reactor.callFromThread(self._checked, remote, changelog, err)

    def _checked(self, remote, changelog, err):
        silent = self.mode == 'open'
        if err:
            print("[MovieBrowser] update check failed: %s" % err)
            if not silent:
                self._info(_("Update check failed:\n%s") % err,
                           MessageBox.TYPE_ERROR, 10)
            return
        self.remote = remote
        self.changelog = changelog
        if versionTuple(remote) <= versionTuple(self.current):
            self._mark()
            if not silent:
                self._info(
                    _("You already have the latest version (%s).") %
                    self.current, MessageBox.TYPE_INFO, 5)
            return
        if silent:
            self._waitScreen()
        else:
            self._question()

    def _waitScreen(self):
        """Ask only when the list is on screen: not over a film or a menu"""
        if not self._due():     # already asked by a previous opening
            return
        dialog = self.session.current_dialog
        if dialog.__class__.__name__ in MAIN_SCREENS and getattr(
                dialog, "execing", False):
            self._mark()
            self._question()
            return
        self.tries += 1
        if self.tries < 30:     # one minute, then at the next opening
            reactor.callLater(2, self._waitScreen)

    def _question(self):
        text = _("New version %s available (installed: %s).") % (
            self.remote, self.current)
        if self.changelog:
            text += "\n\n" + self.changelog[:400]
        text += "\n\n" + _("Install now?")
        # default No: OK pressed while scrolling must not start an update
        self.session.openWithCallback(
            self._answer, MessageBox, text, MessageBox.TYPE_YESNO,
            default=self.mode != 'open')

    def _info(self, text, kind, timeout):
        self.session.open(MessageBox, text, kind, timeout=timeout)

    # ---- download and install (thread) ----
    def _answer(self, answer):
        if answer:
            thread = Thread(target=self._download)
            thread.daemon = True
            thread.start()

    def _download(self):
        count, err, folder = 0, None, None
        try:
            folder = mkdtemp(prefix="moviebrowser")
            path = join(folder, "main.tar.gz")
            source = _open(ARCHIVE_URL, 60)
            with open(path, "wb") as out:
                copyfileobj(source, out)
            count = installArchive(path)
        except Exception as e:
            err = str(e)
        finally:
            if folder:
                rmtree(folder, ignore_errors=True)
        reactor.callFromThread(self._installed, count, err)

    def _installed(self, count, err, tries=0):
        dialog = self.session.current_dialog
        if not getattr(dialog, "execing", False) and tries < 30:
            reactor.callLater(1, self._installed, count, err, tries + 1)
            return
        if err:
            print("[MovieBrowser] update failed: %s" % err)
            self._info(_("Update failed:\n%s") % err,
                       MessageBox.TYPE_ERROR, 10)
            return
        self.session.openWithCallback(
            self._restart, MessageBox,
            _("Updated to version %s (%d files).\nRestart GUI now?") % (
                self.remote, count), MessageBox.TYPE_YESNO)

    def _restart(self, answer):
        if answer:
            self.session.open(TryQuitMainloop, 3)
