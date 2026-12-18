import subprocess
import os
import re
import shutil
from logger import logger


class Mega:
    """
    Wrapper around the MegaCMD CLI binaries on Windows.
    Requires `mega-login`, `mega-ls`, `mega-get`, and `mega-put` on PATH.
    Resolves each command to its full path for reliable invocation.
    """
    def __init__(self, use_progress_bar=True):
        # Resolve full paths to CLI binaries
        self.login_cmd = shutil.which('mega-login')
        self.ls_cmd    = shutil.which('mega-ls')
        self.get_cmd   = shutil.which('mega-get')
        self.put_cmd   = shutil.which('mega-put')
        for name, cmd in [('mega-login', self.login_cmd),
                          ('mega-ls', self.ls_cmd),
                          ('mega-get', self.get_cmd),
                          ('mega-put', self.put_cmd)]:
            if not cmd:
                raise RuntimeError(f"Required command '{name}' not found on PATH.")

    def login(self, email=None, password=None):
        """
        Ensure we're logged in to MegaCMD. First try a harmless 'mega-ls /' to check session.
        If not logged in, run 'mega-login email password'.
        This avoids running login repeatedly and locking the account.
        """
        # Test if already logged in by listing root
        test_cmd = [self.ls_cmd, '/']
        try:
            subprocess.run(test_cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            logger.info('Already logged in to Mega')
            return True
        except subprocess.CalledProcessError:
            # Not logged in, attempt login if credentials provided
            if email and password:
                cmd = [self.login_cmd, email, password]
                subprocess.run(cmd, check=True, shell=True)
                return True
            else:
                raise RuntimeError("Not logged in and no credentials provided for mega-login.")
    
    def _ls(self, remote_path):
        """
        Shallow long listing of a remote directory (`mega-ls -l --show-handles`).
        """
        remote_path = remote_path.replace("\\", "/")
        cmd = [self.ls_cmd, '-l', '--show-handles', remote_path]
        try:
            output = subprocess.check_output(cmd, text=True, encoding='utf-8', errors='replace')
            return output.splitlines()
        except subprocess.CalledProcessError as e:
            if e.returncode == 53:
                return []  # Not a directory
            raise

    # FLAGS VERS SIZE DATE TIME HANDLE NAME, e.g.
    # ----    1   2685307153 29Oct2026 21:09:43 H:KZ51yLQT 13 Year Cicada-live@TV-STUDIO-2026-10-29.mp4
    # d---    -            - 28Nov2021 15:48:02 H:CFhjHKCT 01 Archiv
    _LINE = re.compile(
        r"^(?P<flags>\S{4})\s+\S+\s+(?P<size>\d+|-)\s+\S+\s+\S+\s+H:(?P<h>\S+)\s(?P<name>.+)$"
    )

    def list_folder(self, remote_path):
        """
        Immediate contents of a remote directory as a list of dicts:
        'handle', 'name', 'path', 'size' (bytes, None for folders), 'is_folder'.
        """
        remote_path = remote_path.replace("\\", "/").rstrip("/")
        entries = []
        for line in self._ls(remote_path):
            m = self._LINE.match(line.rstrip("\r\n"))
            if not m:
                continue  # header lines
            is_folder = m.group('flags').startswith('d')
            entries.append({
                'handle': m.group('h'),
                'name': m.group('name'),
                'path': f"{remote_path}/{m.group('name')}",
                'size': None if is_folder or m.group('size') == '-' else int(m.group('size')),
                'is_folder': is_folder,
            })
        return entries

    def download(self, remote_path, dest_dir):
        """
        Download a remote file into dest_dir via mega-get. Returns the local file path.
        """
        dest_dir = dest_dir.replace("\\", "/")
        subprocess.run([self.get_cmd, remote_path, dest_dir], check=True)
        return os.path.join(dest_dir, os.path.basename(remote_path))
