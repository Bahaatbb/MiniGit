import argparse
import difflib
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_file

MINIGIT_DIR = ".minigit"
OBJECTS_DIR = os.path.join(MINIGIT_DIR, "objects")
INDEX_FILE = os.path.join(MINIGIT_DIR, "index")
HEAD_FILE = os.path.join(MINIGIT_DIR, "HEAD")
REFS_DIR = os.path.join(MINIGIT_DIR, "refs")
REFS_HEADS_DIR = os.path.join(REFS_DIR, "heads")

# ---------- Utilities ----------


def repo_exists(repo_dir=None):
    base = repo_dir or "."
    return os.path.isdir(os.path.join(base, MINIGIT_DIR)) and os.path.isdir(os.path.join(base, OBJECTS_DIR))


def ensure_repo(repo_base='.'):
    if not repo_exists(repo_base):
        print(
            f"Error: not a minigit repository at {repo_base} (run 'minigit.py init')")
        sys.exit(1)


def sha1_bytes(b: bytes) -> str:
    return hashlib.sha1(b).hexdigest()


def write_file(path: str, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def read_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()

# ---------- Object store ----------


def object_path(sha: str, repo_base: str = '.') -> str:
    return os.path.join(repo_base, MINIGIT_DIR, "objects", sha)


def hash_object(obj_type: str, data: bytes) -> str:
    header = f"{obj_type} {len(data)}".encode()
    full = header + data
    h = sha1_bytes(full)
    return h


def write_object(obj_type, data, repo):
    header = f"{obj_type} {len(data)}".encode() + b"\x00"
    raw = header + data
    sha = hashlib.sha1(raw).hexdigest()
    path = os.path.join(repo, ".minigit", "objects", sha)
    if not os.path.exists(path):
        with open(path, "wb") as f:
            f.write(raw)
    return sha


def read_object(sha, repo):
    path = os.path.join(repo, ".minigit", "objects", sha)
    with open(path, "rb") as f:
        raw = f.read()
    if b"\x00" not in raw:
        raise ValueError(f"Corrupt object {sha}: missing header separator")
    header, body = raw.split(b"\x00", 1)
    obj_type, size_str = header.decode().split(" ", 1)
    size = int(size_str)
    if size != len(body):
        raise ValueError(f"Corrupt object {sha}: size mismatch {size} vs {len(body)}")
    return obj_type, body

# ---------- Index (staging) ----------


def index_path(repo_base='.'):
    return os.path.join(repo_base, MINIGIT_DIR, "index")


def read_index(repo_base='.'):
    p = index_path(repo_base)
    if not os.path.exists(p):
        return []
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def write_index(paths, repo_base='.'):
    os.makedirs(os.path.join(repo_base, MINIGIT_DIR), exist_ok=True)
    with open(index_path(repo_base), "w", encoding="utf-8") as f:
        json.dump(sorted(list(set(paths))), f, indent=2)


def add_paths(paths, repo_base='.'):
    idx = set(read_index(repo_base))
    for p in paths:
        p = os.path.join(repo_base, p) if repo_base != '.' else p
        p = str(p)
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                for fn in files:
                    fp = os.path.join(root, fn)
                    idx.add(os.path.relpath(fp, repo_base))
        else:
            if not os.path.exists(p):
                print(f"warning: {p} does not exist, skipping")
            else:
                idx.add(os.path.relpath(p, repo_base))
    write_index(sorted(idx), repo_base)
    print(f"Added {len(idx)} paths to index")

# ---------- Tree building ----------


def build_tree_from_index(index_paths, repo_base='.'):
    root = {}
    for relpath in index_paths:
        parts = Path(relpath).parts
        node = root
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                node.setdefault("__files__", {})[part] = relpath
            else:
                node = node.setdefault(part, {})

    def write_tree(node):
        tree = {"files": {}, "trees": {}}
        for name, rel in node.get("__files__", {}).items():
            data = read_file(os.path.join(repo_base, rel))
            h = write_object("blob", data, repo_base)
            tree["files"][name] = h
        for name, subtree in node.items():
            if name == "__files__":
                continue
            subhash = write_tree(subtree)
            tree["trees"][name] = subhash
        raw = json.dumps(tree, sort_keys=True).encode("utf-8")
        return write_object("tree", raw, repo_base)

    return write_tree(root)

# ---------- Refs & HEAD ----------


def refs_heads_path(repo_base='.'):
    return os.path.join(repo_base, MINIGIT_DIR, "refs", "heads")


def write_ref(ref_path: str, value: str, repo_base='.'):
    full = os.path.join(repo_base, MINIGIT_DIR, ref_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(value)


def read_ref(ref_path: str, repo_base='.'):
    full = os.path.join(repo_base, MINIGIT_DIR, ref_path)
    if not os.path.exists(full):
        return None
    return open(full, "r", encoding="utf-8").read().strip()


def write_head_ref(ref: str, repo_base='.'):
    os.makedirs(os.path.join(repo_base, MINIGIT_DIR), exist_ok=True)
    with open(os.path.join(repo_base, MINIGIT_DIR, "HEAD"), "w", encoding="utf-8") as f:
        if ref.startswith('refs/'):
            f.write(f"ref: {ref}")
        else:
            f.write(ref)


def read_head_ref(repo_base='.'):
    p = os.path.join(repo_base, MINIGIT_DIR, "HEAD")
    if not os.path.exists(p):
        return None
    content = open(p, "r", encoding="utf-8").read().strip()
    if content.startswith('ref: '):
        return content[len('ref: '):]
    return content


def resolve_ref_or_commit(name: str, repo_base='.') -> str:
    heads = refs_heads_path(repo_base)
    candidate = os.path.join(heads, name)
    if os.path.exists(candidate):
        return read_ref(os.path.join('refs', 'heads', name), repo_base)
    if name.startswith('refs/'):
        return read_ref(name, repo_base)
    return resolve_prefix(name, repo_base)

# ---------- Commits ----------


def commit_tree(tree_hash: str, message: str, parent: str = None, repo_base='.') -> str:
    commit = {
        "tree": tree_hash,
        "parent": parent,
        "message": message,
        "author": os.getenv("USER", "unknown"),
        "timestamp": int(time.time()),
    }
    raw = json.dumps(commit, sort_keys=True).encode("utf-8")
    h = write_object("commit", raw, repo_base)
    return h

# ---------- Log / show ----------


def show_log(start=None, repo_base='.'):
    if start is None:
        start = read_head_ref(repo_base)
        if start and start.startswith('refs/'):
            start = read_ref(start, repo_base)
    if not start:
        print("no commits yet")
        return
    cur = start
    while cur:
        t, raw = read_object(cur, repo_base)
        if t != "commit":
            print(f"object {cur} is not a commit")
            return
        commit = json.loads(raw.decode("utf-8"))
        ts = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(commit['timestamp']))
        print(f"commit {cur} \n Author: {commit['author']} \n Date:   {ts} {commit['message']}")
        cur = commit.get("parent")

# ---------- Status ----------

def status(repo_base='.'):
    ensure_repo(repo_base)
    idx = read_index(repo_base)
    head = read_head_ref(repo_base)
    print("HEAD:", head)
    if idx:
        print("Staged files:")
        for p in idx:
            print("  ", p)
    else:
        print("No staged files. Use 'minigit.py add <paths>' to stage files")

# ---------- Checkout / restore ----------

def resolve_prefix(prefix: str, repo_base='.') -> str:
    if len(prefix) == 40 and os.path.exists(object_path(prefix, repo_base)):
        return prefix
    objs_dir = os.path.join(repo_base, MINIGIT_DIR, 'objects')
    if not os.path.isdir(objs_dir):
        raise ValueError(f"objects dir missing in {repo_base}")
    matches = [fname for fname in os.listdir(objs_dir) if fname.startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous prefix {prefix}, matches: {matches}")
    raise ValueError(f"No object starts with {prefix}")


def restore_tree(tree_hash: str, target_dir: str = ".", repo_base='.'):
    t, raw = read_object(tree_hash, repo_base)
    if t != "tree":
        raise ValueError("not a tree")
    tree = json.loads(raw.decode("utf-8"))

    def write_tree_contents(tree_dict, path):
        os.makedirs(path, exist_ok=True)
        for name, h in tree_dict.get("files", {}).items():
            typ, data = read_object(h, repo_base)
            assert typ == "blob"
            with open(os.path.join(path, name), "wb") as f:
                f.write(data)
        for name, th in tree_dict.get("trees", {}).items():
            sub = json.loads(read_object(th, repo_base)[1].decode())
            write_tree_contents(sub, os.path.join(path, name))

    write_tree_contents(tree, target_dir)


def checkout(name: str, repo_base='.'):
    ensure_repo(repo_base)
    heads_dir = refs_heads_path(repo_base)
    branch_path = os.path.join(heads_dir, name)
    if os.path.exists(branch_path):
        commit_hash = read_ref(os.path.join('refs', 'heads', name), repo_base)
        write_head_ref(os.path.join('refs', 'heads', name), repo_base)
        print(f"Switched to branch '{name}' -> {commit_hash}")
        if commit_hash:
            t, raw = read_object(commit_hash, repo_base)
            if t != 'commit':
                raise ValueError('branch does not point to a commit')
            tree_hash = json.loads(raw.decode())['tree']
            restore_tree(tree_hash, '.', repo_base)
        return
    commit_hash = resolve_prefix(name, repo_base)
    t, raw = read_object(commit_hash, repo_base)
    if t != "commit":
        raise ValueError("not a commit")
    commit = json.loads(raw.decode("utf-8"))
    tree_hash = commit["tree"]
    restore_tree(tree_hash)
    write_head_ref(commit_hash, repo_base)
    print(f"Checked out {commit_hash} (detached HEAD)")

# ---------- Show tree ----------

def show_tree(name: str, repo_base='.'):
    ensure_repo(repo_base)
    commit_hash = resolve_ref_or_commit(name, repo_base)
    if not commit_hash:
        raise ValueError('commit not found')
    t, raw = read_object(commit_hash, repo_base)
    if t != "commit":
        raise ValueError("not a commit")
    commit = json.loads(raw.decode("utf-8"))
    tree_hash = commit["tree"]

    def collect(tree_hash, prefix=""):
        t, raw = read_object(tree_hash, repo_base)
        tree = json.loads(raw.decode("utf-8"))
        out = []
        for name in sorted(tree.get("files", {}).keys()):
            out.append({"path": os.path.join(prefix, name), "type": "blob", "hash": tree.get("files")[name]})
        for name in sorted(tree.get("trees", {}).keys()):
            out.append({"path": os.path.join(prefix, name), "type": "tree", "hash": tree.get("trees")[name]})
            out.extend(collect(tree.get("trees")[name], os.path.join(prefix, name)))
        return out

    return collect(tree_hash)

# ---------- Diff ----------

def collect_files_from_commit(commit_hash: str, repo_base='.'):
    t, raw = read_object(commit_hash, repo_base)
    commit = json.loads(raw.decode())
    tree_hash = commit["tree"]

    out = {}

    def walk(tree_hash, prefix=""):
        t, raw = read_object(tree_hash, repo_base)
        tree = json.loads(raw.decode())
        for name, h in tree.get("files", {}).items():
            out[os.path.join(prefix, name)] = h
        for name, th in tree.get("trees", {}).items():
            walk(th, os.path.join(prefix, name))

    walk(tree_hash)
    return out


def diff_commits(a, b, repo_base='.'):
    a = resolve_ref_or_commit(a, repo_base)
    b = resolve_ref_or_commit(b, repo_base)
    fa = collect_files_from_commit(a, repo_base)
    fb = collect_files_from_commit(b, repo_base)

    keys = sorted(set(list(fa.keys()) + list(fb.keys())))
    diffs = []
    for k in keys:
        ha = fa.get(k)
        hb = fb.get(k)
        if ha == hb:
            continue
        sa = read_object(ha, repo_base)[1].decode("utf-8").splitlines() if ha else []
        sb = read_object(hb, repo_base)[1].decode("utf-8").splitlines() if hb else []
        ud = ''.join(difflib.unified_diff(sa, sb, fromfile=f"a/{k}", tofile=f"b/{k}", lineterm=""))
        diffs.append({"path": k, "diff": ud})
    return diffs

# ---------- Reachability (collect objects) ----------

def collect_objects_from_commit(commit_hash: str, repo_base='.'):
    seen = set()

    def walk_commit(ch):
        if ch in seen:
            return
        seen.add(ch)
        t, raw = read_object(ch, repo_base)
        if t != 'commit':
            return
        commit = json.loads(raw.decode())
        tree = commit['tree']
        walk_tree(tree)
        parent = commit.get('parent')
        if parent:
            walk_commit(parent)

    def walk_tree(th):
        if th in seen:
            return
        seen.add(th)
        t, raw = read_object(th, repo_base)
        if t != 'tree':
            return
        tree = json.loads(raw.decode())
        for h in tree.get('files', {}).values():
            if h not in seen:
                seen.add(h)
        for subtree in tree.get('trees', {}).values():
            walk_tree(subtree)

    walk_commit(commit_hash)
    return seen

# ---------- Push / Pull ----------

def push(remote_path: str, branch: str, repo_base='.'):
    if not repo_exists(repo_base):
        raise SystemExit('local repo missing')
    if not repo_exists(remote_path):
        raise SystemExit('remote repo missing')
    local_ref = os.path.join('refs', 'heads', branch)
    commit_hash = read_ref(local_ref, repo_base)
    if not commit_hash:
        raise SystemExit(f"local branch {branch} not found or empty")
    objs = collect_objects_from_commit(commit_hash, repo_base)
    for h in objs:
        src = object_path(h, repo_base)
        dst = object_path(h, remote_path)
        if not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
    remote_ref_path = os.path.join(remote_path, MINIGIT_DIR, 'refs', 'heads', branch)
    os.makedirs(os.path.dirname(remote_ref_path), exist_ok=True)
    with open(remote_ref_path, 'w', encoding='utf-8') as f:
        f.write(commit_hash)
    return commit_hash


def pull(remote_path: str, branch: str, repo_base='.'):
    if not repo_exists(repo_base):
        raise SystemExit('local repo missing')
    if not repo_exists(remote_path):
        raise SystemExit('remote repo missing')
    remote_ref_path = os.path.join(remote_path, MINIGIT_DIR, 'refs', 'heads', branch)
    if not os.path.exists(remote_ref_path):
        raise SystemExit('remote branch not found')
    with open(remote_ref_path, 'r', encoding='utf-8') as f:
        commit_hash = f.read().strip()
    objs = collect_objects_from_commit(commit_hash, remote_path)
    for h in objs:
        src = object_path(h, remote_path)
        dst = object_path(h, repo_base)
        if not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
    local_ref_path = os.path.join(repo_base, MINIGIT_DIR, 'refs', 'heads', branch)
    os.makedirs(os.path.dirname(local_ref_path), exist_ok=True)
    with open(local_ref_path, 'w', encoding='utf-8') as f:
        f.write(commit_hash)
    return commit_hash

# ---------- Web API & UI ----------

APP_HTML = '''
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>MiniGit Browser</title>
  <style>
    body { font-family: system-ui, -apple-system, Arial; margin: 20px; }
    .container { display: flex; gap: 20px; }
    .panel { border: 1px solid #ddd; padding: 12px; border-radius: 8px; width: 45%; }
    pre { background: #f7f7f7; padding: 10px; overflow: auto; }
    button { padding: 6px 10px; }
    input[type=text] { width: 100%; }
  </style>
</head>
<body>
  <h1>MiniGit Browser</h1>
  <div>
    <label>Repository base (filesystem path): <input id="repo" type="text" value="." /></label>
    <button onclick="loadBranches()">Load Branches</button>
    <button onclick="loadCommits()">Load Commits</button>
  </div>
  <div class="container">
    <div class="panel">
      <h3>Branches</h3>
      <ul id="branches"></ul>
      <h3>Commits</h3>
      <ul id="commits"></ul>
    </div>
    <div class="panel">
      <h3>Tree / File</h3>
      <div id="tree"></div>
      <h3>Actions</h3>
      <div>
        <label>Remote path: <input id="remote" type="text" value="../remote_repo" /></label>
        <label>Branch: <input id="branch" type="text" value="main" /></label>
        <button onclick="doPush()">Push</button>
        <button onclick="doPull()">Pull</button>
      </div>
      <h3>Blob</h3>
      <pre id="blob"></pre>
    </div>
  </div>
  <script>
    async function api(path, method='GET', body=null) {
      const repo = document.getElementById('repo').value || '.';
      const url = '/api' + path + '?repo=' + encodeURIComponent(repo);
      const opts = { method };
      if (body) { opts.headers = {'Content-Type': 'application/json'}; opts.body = JSON.stringify(body); }
      const res = await fetch(url, opts);
      if (!res.ok) { alert('API error: ' + res.statusText); return null; }
      return res.json();
    }

    async function loadBranches() {
      const data = await api('/branches');
      const ul = document.getElementById('branches'); ul.innerHTML = '';
      (data||[]).forEach(b => { const li = document.createElement('li'); li.textContent = b; li.onclick = () => loadCommits(b); ul.appendChild(li); });
    }

    async function loadCommits(branch) {
      const data = await api('/commits' + (branch ? '/' + branch : ''));
      const ul = document.getElementById('commits'); ul.innerHTML = '';
      (data||[]).forEach(c => { const li = document.createElement('li'); li.textContent = c.hash + ' - ' + c.message; li.onclick = () => loadTree(c.hash); ul.appendChild(li); });
    }

    async function loadTree(hash) {
      const data = await api('/tree/' + hash);
      const div = document.getElementById('tree'); div.innerHTML = '';
      (data||[]).forEach(item => {
        const el = document.createElement('div');
        el.textContent = item.path + ' (' + item.type + ')';
        el.onclick = async () => { if (item.type==='blob') { const b = await api('/blob/' + item.hash); document.getElementById('blob').textContent = b.content; } }
        div.appendChild(el);
      });
    }

    async function doPush() {
      const remote = document.getElementById('remote').value;
      const branch = document.getElementById('branch').value;
      const res = await api('/push', 'POST', {remote, branch});
      alert(JSON.stringify(res));
    }

    async function doPull() {
      const remote = document.getElementById('remote').value;
      const branch = document.getElementById('branch').value;
      const res = await api('/pull', 'POST', {remote, branch});
      alert(JSON.stringify(res));
    }
  </script>
</body>
</html>
'''


def make_app():
    if Flask is None:
        raise RuntimeError('Flask not available. Please pip install flask')
    app = Flask('minigit')

    def repo_arg():
        repo = request.args.get('repo', '.')
        return repo

    @app.route('/')
    def index():
        return APP_HTML

    @app.route('/api/branches')
    def api_branches():
        repo = repo_arg()
        if not repo_exists(repo):
            return jsonify([])
        heads = refs_heads_path(repo)
        if not os.path.isdir(heads):
            return jsonify([])
        return jsonify(sorted(os.listdir(heads)))

    @app.route('/api/commits/')
    @app.route('/api/commits/<branch>')
    def api_commits(branch=None):
        repo = repo_arg()
        if not repo_exists(repo):
            return jsonify([])
        # if branch provided, show commits from that branch
        if branch:
            ref = os.path.join('refs', 'heads', branch)
            ch = read_ref(ref, repo)
        else:
            ch = read_head_ref(repo)
            if ch and ch.startswith('refs/'):
                ch = read_ref(ch, repo)
        out = []
        cur = ch
        while cur:
            t, raw = read_object(cur, repo)
            if t != 'commit':
                break
            commit = json.loads(raw.decode())
            out.append({ 'hash': cur, 'message': commit.get('message'), 'timestamp': commit.get('timestamp') })
            cur = commit.get('parent')
        return jsonify(out)

    @app.route('/api/commit/<prefix>')
    def api_commit(prefix):
        repo = repo_arg()
        try:
            ch = resolve_ref_or_commit(prefix, repo)
        except Exception as e:
            return jsonify({'error': str(e)}), 400
        t, raw = read_object(ch, repo)
        if t != 'commit':
            return jsonify({'error': 'not a commit'}), 400
        commit = json.loads(raw.decode())
        return jsonify(commit)

    @app.route('/api/tree/<prefix>')
    def api_tree(prefix):
        repo = repo_arg()
        try:
            ch = resolve_ref_or_commit(prefix, repo)
        except Exception as e:
            return jsonify([])
        items = show_tree(ch, repo)
        return jsonify(items)

    @app.route('/api/blob/<sha>')
    def api_blob(sha):
        repo = repo_arg()
        try:
            typ, data = read_object(sha, repo)
        except Exception as e:
            return jsonify({'error': str(e)}), 404
        if typ != 'blob':
            return jsonify({'error': 'object not a blob'}), 400
        try:
            content = data.decode('utf-8')
        except Exception:
            # binary, return base64
            import base64
            content = base64.b64encode(data).decode('ascii')
        return jsonify({'hash': sha, 'content': content})

    @app.route('/api/diff/<a>/<b>')
    def api_diff(a, b):
        repo = repo_arg()
        try:
            diffs = diff_commits(a, b, repo)
        except Exception as e:
            return jsonify({'error': str(e)}), 400
        return jsonify(diffs)

    @app.route('/api/push', methods=['POST'])
    def api_push():
        repo = repo_arg()
        data = request.get_json() or {}
        remote = data.get('remote')
        branch = data.get('branch')
        if not remote or not branch:
            return jsonify({'error': 'remote and branch required'}), 400
        try:
            ch = push(remote, branch, repo)
            return jsonify({'pushed': ch})
        except Exception as e:
            return jsonify({'error': str(e)}), 400

    @app.route('/api/pull', methods=['POST'])
    def api_pull():
        repo = repo_arg()
        data = request.get_json() or {}
        remote = data.get('remote')
        branch = data.get('branch')
        if not remote or not branch:
            return jsonify({'error': 'remote and branch required'}), 400
        try:
            ch = pull(remote, branch, repo)
            return jsonify({'pulled': ch})
        except Exception as e:
            return jsonify({'error': str(e)}), 400

    return app

# ---------- CLI ----------

def cmd_init(args):
    if repo_exists():
        print("Repository already exists")
        return
    os.makedirs(OBJECTS_DIR, exist_ok=True)
    os.makedirs(REFS_HEADS_DIR, exist_ok=True)
    write_head_ref(os.path.join('refs', 'heads', 'main'))
    print("Initialized empty MiniGit repository in .minigit with branch 'main'")


def cmd_add(args):
    ensure_repo()
    add_paths(args.paths)


def cmd_commit(args):
    ensure_repo()
    idx = read_index()
    if not idx:
        print("Nothing staged. Use 'minigit.py add <paths>'")
        return
    tree_hash = build_tree_from_index(idx)
    head = read_head_ref()
    parent = None
    if head:
        if head.startswith('refs/'):
            parent = read_ref(head)
        else:
            parent = head
    commit_hash = commit_tree(tree_hash, args.message, parent)
    p = os.path.join(MINIGIT_DIR, 'HEAD')
    content = open(p).read().strip() if os.path.exists(p) else ''
    if content.startswith('ref: '):
        refpath = content[len('ref: '):]
        write_ref(refpath, commit_hash)
    else:
        write_head_ref(commit_hash)
    write_index([])
    print(f"Committed {commit_hash}")


def cmd_log(args):
    ensure_repo()
    show_log()


def cmd_status(args):
    ensure_repo()
    status()


def cmd_checkout(args):
    ensure_repo()
    checkout(args.name)


def cmd_show_tree(args):
    ensure_repo()
    items = show_tree(args.name)
    for it in items:
        print(it)


def cmd_diff(args):
    ensure_repo()
    d = diff_commits(args.a, args.b)
    for item in d:
        print(item['path'])
        print(item['diff'])


def cmd_branch(args):
    ensure_repo()
    heads = refs_heads_path()
    os.makedirs(heads, exist_ok=True)
    if args.create:
        head = read_head_ref()
        if head and head.startswith('refs/'):
            cur = read_ref(head)
        else:
            cur = head
        if not cur:
            print('No commit to branch from (HEAD is empty)')
            return
        write_ref(os.path.join('refs', 'heads', args.create), cur)
        print(f"Created branch {args.create} at {cur}")
        return
    if args.delete:
        p = os.path.join(heads, args.delete)
        if os.path.exists(p):
            os.remove(p)
            print(f"Deleted branch {args.delete}")
        else:
            print(f"Branch {args.delete} not found")
        return
    for name in sorted(os.listdir(heads)):
        print(name)


def cmd_push(args):
    ensure_repo()
    commit_hash = push(args.remote, args.branch)
    print(f"Pushed {commit_hash}")


def cmd_pull(args):
    ensure_repo()
    commit_hash = pull(args.remote, args.branch)
    print(f"Pulled {commit_hash}")


def cmd_web(args):
    if Flask is None:
        print('Flask not installed. Run: pip install flask')
        return
    app = make_app()
    print(f"Starting web UI on port {args.port} (repo base '.')")
    app.run(host='127.0.0.1', port=args.port, debug=False)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="minigit.py")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init")
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser("add")
    p_add.add_argument("paths", nargs="+")
    p_add.set_defaults(func=cmd_add)

    p_commit = sub.add_parser("commit")
    p_commit.add_argument("-m", "--message", required=True)
    p_commit.set_defaults(func=cmd_commit)

    p_log = sub.add_parser("log")
    p_log.set_defaults(func=cmd_log)

    p_status = sub.add_parser("status")
    p_status.set_defaults(func=cmd_status)

    p_checkout = sub.add_parser("checkout")
    p_checkout.add_argument("name")
    p_checkout.set_defaults(func=cmd_checkout)

    p_show = sub.add_parser("show-tree")
    p_show.add_argument("name")
    p_show.set_defaults(func=cmd_show_tree)

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("a")
    p_diff.add_argument("b")
    p_diff.set_defaults(func=cmd_diff)

    p_branch = sub.add_parser("branch")
    p_branch.add_argument("-c", "--create", help="create branch at HEAD")
    p_branch.add_argument("-d", "--delete", dest="delete", help="delete branch")
    p_branch.set_defaults(func=cmd_branch)

    p_push = sub.add_parser("push")
    p_push.add_argument("remote")
    p_push.add_argument("branch")
    p_push.set_defaults(func=cmd_push)

    p_pull = sub.add_parser("pull")
    p_pull.add_argument("remote")
    p_pull.add_argument("branch")
    p_pull.set_defaults(func=cmd_pull)

    p_web = sub.add_parser("web")
    p_web.add_argument("--port", type=int, default=5000)
    p_web.set_defaults(func=cmd_web)

    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return
    args.func(args)


if __name__ == "__main__":
    main()
