#!/usr/bin/env python3
"""Hard size cap for the per-group HDD directory mounted at /data.

`/home/cloud` is an existing directory tree on the HDD (not the SSD). The
14T filesystem cannot enable project quotas while it is mounted, so the cap
is a fixed-size ext4 image. Writes past that size fail with ENOSPC. The
image lives next to the home directory and is loop-mounted at
`<GROUP_DATA_ROOT>/<name>/data` before the pod starts.
"""
import os
import subprocess

import siteconf

DATA_MOUNT = "/data"


def storage_bytes(storage):
    """Parse a Kubernetes-style quantity into bytes. Bare numbers are GiB."""
    s = str(storage).strip()
    if not s:
        raise ValueError("empty storage")
    units = (("Ti", 1024 ** 4), ("Gi", 1024 ** 3), ("Mi", 1024 ** 2),
             ("Ki", 1024), ("T", 1000 ** 4), ("G", 1000 ** 3),
             ("M", 1000 ** 2), ("K", 1000))
    for suf, mul in units:
        if s.endswith(suf):
            return int(float(s[:-len(suf)]) * mul)
    return int(float(s) * (1024 ** 3))


def paths(name):
    root = siteconf.GROUP_DATA_ROOT.rstrip("/")
    base = f"{root}/{name}"
    return f"{base}/data.img", f"{base}/data"


def ensure_script(name, storage):
    """Shell that creates and mounts the image. Idempotent. Runs as root."""
    nbytes = storage_bytes(storage)
    if nbytes < 1024 ** 3:
        raise ValueError("HDD data volume must be at least 1Gi")
    img, mnt = paths(name)
    uid = siteconf.CLOUD_UID
    # The fstab line is matched exactly so a second ensure does not duplicate it.
    line = f"{img} {mnt} ext4 loop,nofail 0 0"
    return f"""set -euo pipefail
img={img}
mnt={mnt}
mkdir -p "$(dirname "$img")"
if [ ! -e "$img" ]; then
  fallocate -l {nbytes} "$img"
  mkfs.ext4 -F -q -m 0 -E lazy_itable_init=1,lazy_journal_init=1 "$img"
fi
mkdir -p "$mnt"
if ! findmnt -n "$mnt" >/dev/null 2>&1; then
  mount -o loop "$img" "$mnt"
fi
chown {uid}:{uid} "$mnt"
chmod 750 "$mnt"
grep -qxF {subprocess.list2cmdline([line])} /etc/fstab || printf '%s\\n' {subprocess.list2cmdline([line])} >> /etc/fstab
"""


def rename_tree_script(old, new, storage):
    """Move one group's directory on the node that already holds it.

    Unmounts the loop image first so ``mv`` takes the file, not the mount.
    Mounts it again only when ``data.img`` came along. ``/etc/fstab`` is
    rewritten only when it already mentions that image.

    Release uses a *lazy* unmount fallback: a running pod (or a kubelet mount
    namespace that still references the path) keeps the loop mount "busy", so a
    plain ``umount`` fails and — under ``set -e`` — aborts the whole rename.
    ``umount -l`` detaches the mount from the namespace, which is all ``mv``
    needs; the backing device is freed once the last reference drops.
    """
    root = siteconf.GROUP_DATA_ROOT.rstrip("/")
    old_img, old_mnt = paths(old)
    mount_new = ensure_script(new, storage)
    return f"""set -euo pipefail
old={root}/{old}
new={root}/{new}
if [ ! -d "$old" ]; then
  echo "missing $old" >&2
  exit 1
fi
if [ -e "$new" ]; then
  echo "exists $new" >&2
  exit 1
fi
if findmnt -n {old_mnt} >/dev/null 2>&1; then
  umount {old_mnt} 2>/dev/null || umount -l {old_mnt} 2>/dev/null || umount -f {old_mnt} 2>/dev/null || true
fi
if [ -f {old_img} ] && grep -qF {old_img} /etc/fstab; then
  grep -vF {old_img} /etc/fstab > /etc/fstab.yatterra-rename
  mv /etc/fstab.yatterra-rename /etc/fstab
fi
mv "$old" "$new"
if [ -f "$new/data.img" ]; then
{mount_new}
fi
"""


def unmount_script(name):
    """Unmount the group's /data image so a later tar copies the file.

    Falls back to a lazy unmount when the mount is held by a pod / kubelet
    namespace (otherwise a plain ``umount`` aborts under ``set -e``).
    """
    img, mnt = paths(name)
    return f"""set -euo pipefail
if findmnt -n {mnt} >/dev/null 2>&1; then
  umount {mnt} 2>/dev/null || umount -l {mnt} 2>/dev/null || umount -f {mnt} 2>/dev/null || true
fi
if [ -f {img} ] && grep -qF {img} /etc/fstab; then
  grep -vF {img} /etc/fstab > /etc/fstab.yatterra-rename
  mv /etc/fstab.yatterra-rename /etc/fstab
fi
"""


def erase_script(name):
    """Unmount the loop image, drop its fstab line, and remove the group tree.

    A mounted image must be unmounted first. ``rm`` of a live mount deletes
    the files inside the image and then leaves the mount point behind.
    Lazy unmount is tried when a pod / kubelet namespace still holds the mount,
    so deletion no longer leaves ``target is busy`` residue behind.

    Deleting the backing file while a loop device is still bound to it cannot
    be undone: the device dangles as ``/dev/loopN (…deleted)`` with an ext4
    superblock that no namespace or fd can reach, so it can never be detached
    (``losetup -d`` returns 0 yet does nothing). Therefore the tree is removed
    **only after** the loop is provably free; a loop we cannot free is reported
    as residue and the file is kept, rather than dangling.
    """
    import shlex
    img, mnt = paths(name)
    root = os.path.dirname(img)
    qimg, qmnt, qroot = (shlex.quote(p) for p in (img, mnt, root))
    return f"""set -u
if findmnt -n {qmnt} >/dev/null 2>&1; then
  umount {qmnt} 2>/dev/null || umount -l {qmnt} 2>/dev/null || umount -f {qmnt} 2>/dev/null || exit 1
fi
# Best effort: unmount the loop in any *other* namespace (kubelet / pod) that
# still references it, so autoclear can fire when the last reference drops.
for dev in $(losetup -j {qimg} -O NAME --noheadings 2>/dev/null); do
  [ -e "$dev" ] || continue
  for pid in $(ls /proc 2>/dev/null | grep -E '^[0-9]+$'); do
    if grep -q "$dev" /proc/"$pid"/mountinfo 2>/dev/null; then
      tgt=$(awk -v d="$dev" '$0 ~ d {{for(i=1;i<=NF;i++) if($i=="-"){{print $(i+2); exit}}}}' /proc/"$pid"/mountinfo 2>/dev/null)
      [ -n "$tgt" ] && nsenter -m -t "$pid" umount -l "$tgt" 2>/dev/null || true
    fi
  done
done
# Detach the loop device(s) bound to this image and *verify* the detach took.
# A lazy unmount frees the mount but leaves the loop registered; autoclear then
# defers detach until the last reference drops, so give it a moment and re-check.
for dev in $(losetup -j {qimg} -O NAME --noheadings 2>/dev/null); do
  for i in 1 2 3; do
    losetup -d "$dev" 2>/dev/null || true
    losetup -a 2>/dev/null | grep -q "^$dev:" || break
    sleep 1
  done
done
still=$(losetup -j {qimg} -O NAME --noheadings 2>/dev/null | tr '\\n' ' ')
if [ -n "$still" ]; then
  echo "残留 loop $still 仍绑定 {qimg},保留磁盘" >&2
  exit 1
fi
if [ -f {qimg} ] && grep -qF {qimg} /etc/fstab; then
  grep -vF {qimg} /etc/fstab > /etc/fstab.yatterra-rename
  mv /etc/fstab.yatterra-rename /etc/fstab
fi
rm -rf {qroot}
if [ -e {qroot} ] || findmnt -n {qmnt} >/dev/null 2>&1; then
  echo "残留 {root}" >&2
  exit 1
fi
"""


def ensure(name, storage, node=None):
    """Create the capped image on the group's node. Returns (ok, output)."""
    import nodes
    script = ensure_script(name, storage)
    return _run(node, script, timeout=900)


def probe_script(name):
    """Print ``SIZE <bytes>`` and ``MOUNTED 0|1`` for one group's image."""
    img, mnt = paths(name)
    return f"""size=0
if [ -f {img} ]; then size=$(stat -c %s {img}); fi
mounted=0
if findmnt -n {mnt} >/dev/null 2>&1; then mounted=1; fi
echo "SIZE $size"
echo "MOUNTED $mounted"
"""


def grow_script(name, storage):
    """Grow ``data.img`` up to ``storage``. Never shrinks. Idempotent.

    A mounted ext4 image does not see a larger file until the loop device
    rereads its size (``losetup -c``). ``resize2fs`` then grows the filesystem
    while the pod still has ``/data`` open.
    """
    nbytes = storage_bytes(storage)
    if nbytes < 1024 ** 3:
        raise ValueError("HDD data volume must be at least 1Gi")
    img, mnt = paths(name)
    mount = ensure_script(name, storage)
    return f"""set -euo pipefail
img={img}
mnt={mnt}
want={nbytes}
if [ ! -e "$img" ]; then
{mount}
  echo "STATUS created"
  exit 0
fi
size=$(stat -c %s "$img")
if [ "$size" -eq "$want" ]; then
{mount}
  echo "STATUS same"
  exit 0
fi
if [ "$size" -gt "$want" ]; then
  echo "STATUS shrink"
  echo "DETAIL have=$size want=$want"
  exit 2
fi
fallocate -l "$want" "$img"
if findmnt -n "$mnt" >/dev/null 2>&1; then
  src=$(findmnt -n -o SOURCE "$mnt")
  losetup -c "$src"
  resize2fs "$src"
else
  resize2fs -f "$img"
fi
{mount}
echo "STATUS grew"
"""


def _run(node, script, timeout=900):
    """Run a root script on ``node``. Returns (ok, combined output)."""
    import nodes
    if nodes.is_local(node):
        try:
            r = subprocess.run(["bash", "-c", script], capture_output=True,
                               text=True, timeout=timeout)
        except Exception as e:
            return False, str(e)
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    return nodes.run_on(node, script, timeout=timeout)


def parse_probe(text):
    """``{"image_bytes": int, "mounted": bool}`` from ``probe_script`` output."""
    size, mounted = 0, False
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "SIZE":
            try:
                size = int(parts[1])
            except ValueError:
                size = 0
        elif len(parts) == 2 and parts[0] == "MOUNTED":
            mounted = parts[1] == "1"
    return {"image_bytes": size, "mounted": mounted}


def probe(name, node=None):
    """Read image size and mount state. Returns the parse_probe dict.

    A failed SSH call raises RuntimeError. A missing image is size 0, not an error.
    """
    ok, out = _run(node, probe_script(name), timeout=30)
    if not ok and "SIZE" not in (out or ""):
        raise RuntimeError((out or "probe failed").strip()[:300])
    return parse_probe(out)


def grow(name, storage, node=None):
    """Grow or create the image. Returns ``(status, detail)``.

    ``status`` is ``created``, ``same``, or ``grew``. A smaller request raises
    ValueError. Any other failure raises RuntimeError.
    """
    ok, out = _run(node, grow_script(name, storage), timeout=900)
    status = ""
    for line in (out or "").splitlines():
        if line.startswith("STATUS "):
            status = line.split(None, 1)[1].strip()
    if status == "shrink" or (not ok and "STATUS shrink" in (out or "")):
        raise ValueError(f"/data 不能缩小（{out.strip()[:200]}）")
    if not ok or status not in ("created", "same", "grew"):
        raise RuntimeError(f"扩容 /data 失败: {(out or '').strip()[:400]}")
    return status, (out or "").strip()[-400:]
