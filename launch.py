"""Start the localhost app without leaving a Windows console open."""
import json
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

root = Path(__file__).resolve().parent
url = 'http://127.0.0.1:8765'


def ready():
    try:
        with urllib.request.urlopen(url+'/api/health', timeout=1) as response:
            return json.load(response).get('application') == 'edge-journal'
    except (OSError, ValueError):
        return False


if not ready():
    (root/'data').mkdir(exist_ok=True)
    with (root/'data'/'server.log').open('a') as log:
        process = subprocess.Popen([sys.executable,str(root/'journal.py')],cwd=root,
                                   stdout=log,stderr=log,
                                   creationflags=subprocess.CREATE_NO_WINDOW if sys.platform=='win32' else 0)
    for _ in range(30):
        if ready():
            (root/'data'/'server.pid').write_text(str(process.pid))
            break
        if process.poll() is not None:
            raise SystemExit('Could not start Edge Journal. Check data/server.log; port 8765 may be occupied.')
        time.sleep(.1)
    else:
        raise SystemExit('Server did not become ready. Check data/server.log.')
webbrowser.open(url)
print('Edge Journal is running at '+url)
