"""Keep a copy of the contacts on another Mac that has no address book of its own.

The other Mac gets names and handles only (chatdb.export_contacts), never who is
texted or when. Nothing announces an edit in Google Contacts, so the copy is
compared after each tool call, when chatdb has the merged contacts at hand, and
once at start; it is sent only when it changed.
"""

import hashlib
import json
import subprocess
import threading

import chatdb

# Written beside the old copy and moved over it, so a reader never sees half a file.
# It ends by printing the hash of what is on disk there: the proof it arrived.
RECEIVE = ("set -e; umask 077; mkdir -p ~/.config/chatdb; cd ~/.config/chatdb; "
           "cat > contacts.json.new; mv contacts.json.new contacts.json; shasum -a 256 contacts.json")


class ContactsCopy:
    def __init__(self, host: str, report):
        self.host = host
        self.report = report
        self.sent = None
        self._asked = threading.Event()
        self._asked.set()

    def start(self) -> None:
        threading.Thread(target=self._run, name="contacts-copy", daemon=True).start()

    def check(self) -> None:
        """Ask for a comparison. Returns at once; the work is on the thread."""
        self._asked.set()

    def _run(self) -> None:
        while True:
            self._asked.wait()
            self._asked.clear()
            self.sync()

    def sync(self) -> None:
        """Send the contacts if they differ from what was last sent. A failure is
        reported, and tried again at the next check because `sent` is unchanged."""
        try:
            body = json.dumps(chatdb.export_contacts(), ensure_ascii=False, indent=0).encode()
            digest = hashlib.sha256(body).hexdigest()
            if digest == self.sent:
                return
            done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", self.host, RECEIVE],
                                  input=body, capture_output=True, timeout=60)
            if done.returncode:
                raise RuntimeError(f"ssh exited {done.returncode}: {done.stderr.decode(errors='replace').strip()}")
            if done.stdout.decode().split()[:1] != [digest]:
                raise RuntimeError("the file there is not the one sent")
            self.sent = digest
        except Exception as e:  # noqa: BLE001
            self.report(f"contacts not copied to {self.host}: {type(e).__name__}: {e}")
