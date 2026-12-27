#!/bin/bash
# Runs in the image from the "test" stage of the Dockerfile: docker run --rm --privileged -u 0 -v /srv/x IMAGE tests/nfs/run.sh
# Starts an NFS server on a scratch folder, mounts it and runs the swap tests there, or with QUEUE=1 those of the queue. RESTART=5 also kills the server while they run.
set -u; cd "$(dirname "$0")/.." || exit 1; mkdir -p /srv/x /mnt/x /run/rpcbind /run/dbus /var/run/ganesha /var/lib/nfs/ganesha; chmod 777 /srv/x
cat > /etc/ganesha/ganesha.conf <<'C'
NFS_CORE_PARAM { Protocols = 4; NFS_Port = 2049; Enable_NLM = false; Enable_RQUOTA = false; }
NFSv4 { Grace_Period = 5; Lease_Lifetime = 5; Graceless = true; Only_Numeric_Owners = true; RecoveryBackend = fs; }
EXPORT { Export_Id = 1; Path = /srv/x; Pseudo = /x; Access_Type = RW; Squash = No_Root_Squash; SecType = sys; Protocols = 4; FSAL { Name = VFS; } }
C
serve(){ rpcbind 2>/dev/null; ganesha.nfsd -L /tmp/ganesha.log -f /etc/ganesha/ganesha.conf -p /run/ganesha.pid; }
serve; for _ in $(seq 20); do mount -t nfs4 -o vers=4.2,hard,timeo=600,retrans=2,rsize=1048576,wsize=1048576 127.0.0.1:/x /mnt/x 2>/tmp/mnt.err && break; sleep 1; done
if [ "$(findmnt -n -o FSTYPE /mnt/x)" != nfs4 ]; then echo "NOT MOUNTED, no test was run"; cat /tmp/mnt.err; tail -15 /tmp/ganesha.log; exit 1; fi
findmnt -n -o FSTYPE,OPTIONS /mnt/x | cut -c1-150
if [ "${QUEUE:-}" ]; then
  mkdir -p /mnt/y; mount -t nfs4 -o vers=4.2,hard,nosharecache 127.0.0.1:/x /mnt/y || exit 1   # like another machine
  mkdir -m 777 /tmp/db; export HOME=/tmp AV1_REENCODE_PGDATA=/tmp/db/x AV1_REENCODE_OTHER=/mnt/x=/mnt/y PYTHONDONTWRITEBYTECODE=1
  if [ "${RESTART:-}" ]; then (for r in $(seq ${RESTART}); do sleep 12; kill -9 $(pgrep ganesha.nfsd); sleep 1; serve; echo "server killed and restarted ($r)"; done) & fi
  setpriv --reuid 1000 --regid 1000 --clear-groups python3 test_fleet.py /mnt/x/f ${CHAOS:-25}; r=$?; umount -l /mnt/y /mnt/x; exit $r
fi
(timeout 80 python3 test_parallel.py /mnt/x 15 nfs; echo "parallel test exit $?") > /tmp/par 2>&1 &
N=${SHARDS:-12}; for k in $(seq 0 $((N-1))); do python3 test_swap.py /mnt/x $k/$N > /tmp/s$k 2>&1 & done
if [ "${RESTART:-}" ]; then for r in $(seq ${RESTART}); do sleep 3; n=$(pgrep -fc "test_swap.py /mnt/x"); kill -9 $(pgrep ganesha.nfsd); sleep 1; serve; echo "server killed and restarted ($r) with $n test groups running"; [ "$n" = 0 ] && break; done; fi
wait 2>/dev/null; cat /tmp/par; cat /tmp/s[0-9]* | grep -v '^checks' | sort | uniq -c | head -30; awk '/^checks/{p+=$3;f+=$5;n++}END{print n" shards on NFS, passed",p,"failed",f;exit !(n==N&&!f)}' N="$N" /tmp/s[0-9]* && grep -q "^parallel test exit 0" /tmp/par; r=$?; umount -l /mnt/x; exit $r
