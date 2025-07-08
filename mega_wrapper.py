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
        Shallow list of a remote directory. Returns lines from `mega-ls --show-handles`.
        """
        remote_path = remote_path.replace("\\", "/")
        cmd = [self.ls_cmd, '--show-handles', remote_path]
        try:
            output = subprocess.check_output(cmd, text=True, encoding='utf-8', errors='replace')
            return output.splitlines()
        except subprocess.CalledProcessError as e:
            if e.returncode == 53:
                return []  # Not a directory
            raise


    def get_nodes(self, remote_path):
        """
        List immediate contents of a remote directory.
        Returns a dict mapping handle -> node with keys:
        'h': handle, 'path': full path, 't': type (1=folder,0=file),
        'p': parent path, 'name': name
        """
        pattern = re.compile(r"^(?P<name>.+?)\s+<H:(?P<h>\w+)>$")
        file_pattern = re.compile(r".+\.[a-zA-Z0-9]{1,5}$")
        
        nodes = {}
        for line in self._ls(remote_path):
            m = pattern.match(line.strip())
            if not m:
                continue
            name = m.group('name')
            handle = m.group('h')
            fullpath = os.path.join(remote_path, name).replace("\\", "/")
            is_file = file_pattern.match(name) is not None
            nodes[handle] = {
                'h': handle,
                'path': fullpath,
                't': 0 if is_file else 1,
                'p': remote_path,
                'name': name
            }
        return nodes

    def download(self, node, dest_path=None):
        """
        Download a file or folder via mega-get. Accepts a handle or node dict.
        Returns the local filename.
        """
        handle = node['path'] if isinstance(node, dict) else node
        cmd = [self.get_cmd, handle]
        if dest_path:
            dest_path.replace("\\", "/")
            cmd.append(dest_path)
        subprocess.run(cmd, check=True)
        filename = os.path.basename(node['path']) if isinstance(node, dict) else handle
        return os.path.join(dest_path or '.', filename)
    