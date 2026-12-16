# SHFS – Shared-Disk-Dateisystem für VM-Images

SHFS (Shared Hosts File System) ist ein experimentelles Dateisystem in Python als
FUSE-Daemon. Mehrere Hosts mounten dieselbe LUN (iSCSI oder, zum Ausprobieren, eine
Image-Datei) gleichzeitig und legen darauf VM-Images ab. Jede Datei hat clusterweit
entweder genau einen Writer oder beliebig viele Reader. Koordiniert wird über etcd,
wahr ist aber nur, was auf der Disk steht.

Es geht ums Lernen, nicht um Produktionsreife. Grundlage ist die Spezifikation
[SHFS – Shared-Disk-Dateisystem für VM-Images](SHFS_Shared-Disk-Dateisystem_für_VM-Images.pdf).

Auf einem Proxmox-Cluster kann alternativ auch das Cluster-Dateisystem `/etc/pve`
als Lock-Mechanismus verwendet werden. Dies ist unter
[SHFS-Erweiterung: PveCoordinator](SHFS-Erweiterung_PveCoordinator.pdf) spezifiziert
und mit `shfs mount … --coord pve` umgesetzt (siehe [Proxmox VE statt etcd](#proxmox-ve-statt-etcd)).

## Schnellstart (ein Rechner, ohne etcd)

```bash
uv venv .venv && uv pip install -p .venv -e '.[test]'   # oder: pip install -e '.[test]'

.venv/bin/shfs mkfs /tmp/lun.img --size 10G
.venv/bin/shfs dump /tmp/lun.img
mkdir -p /mnt/shfs
.venv/bin/shfs mount /tmp/lun.img /mnt/shfs           # ohne --etcd: nur ein Host!
qemu-img create -f qcow2 /mnt/shfs/vm01.qcow2 20G
fusermount3 -u /mnt/shfs
.venv/bin/shfs fsck /tmp/lun.img
```

Voraussetzungen: Python ≥ 3.11, libfuse3 (`fuse3`), Zugriff auf `/dev/fuse`.

## Zwei Hosts auf einem Rechner (mit etcd)

```bash
docker run -d --name etcd -p 2379:2379 gcr.io/etcd-development/etcd:v3.5.17 \
    /usr/local/bin/etcd --listen-client-urls http://0.0.0.0:2379 \
    --advertise-client-urls http://127.0.0.1:2379

shfs mount /tmp/lun.img /mnt/a --etcd http://127.0.0.1:2379 --host-id a &
shfs mount /tmp/lun.img /mnt/b --etcd http://127.0.0.1:2379 --host-id b &

exec 3>>/mnt/a/vm01.qcow2      # A öffnet schreibend
cat /mnt/b/vm01.qcow2          # -> Device or resource busy
```

Das Log jedes Daemons nennt bei jeder Lock-, Journal- und Allokationsaktion die Host-ID;
zwei Logs nebeneinander lesen sich wie ein Protokoll.

## Befehle

| Befehl | Zweck |
|---|---|
| `shfs mkfs <dev> [--size 10G] [--uuid …]` | Dateisystem anlegen (mit `--size` auch die sparse Image-Datei) |
| `shfs dump <dev> [--inode N] [--all]` | Superblock, Journal-Header, belegte Extents und Inodes anzeigen |
| `shfs fsck <dev> [--repair] [--etcd URL \| --coord pve]` | Konsistenz prüfen; mit `--etcd` oder `--coord pve` online unter dem Meta-Lock |
| `shfs mount <dev> <mnt> --etcd URL --host-id ID` | FUSE-Mount im Vordergrund; `--allow-other`, `-v`, `--debug` |
| `shfs mount <dev> <mnt> --coord pve` | dasselbe mit `/etc/pve` statt etcd, Host-ID ist der PVE-Node-Name |

Crash-Punkte zum Ausprobieren: `SHFS_CRASH_AT=before_commit|after_commit|after_checkpoint`
lässt den Prozess genau dort mit `os._exit(1)` sterben. Danach zeigt `shfs dump` den
COMMITTED-Header, und der nächste Inhaber des Meta-Locks spielt ihn ein.

## Aufbau

Dünne Schichten, jede kennt nur die darunter. Von unten nach oben gelesen:

| Modul | Aufgabe |
|---|---|
| `common.py` | Exceptions (eine pro errno), Logging mit Host-ID, Crash-Punkte |
| `layout.py` | Konstanten, `Superblock`, `Inode`, `JournalHeader`, `pack`/`unpack`, CRC. Keine I/O |
| `blockdev.py` | `BlockDevice`: Metadaten per `O_DIRECT` mit ausgerichteten Puffern, Daten gepuffert, `zero_extent`, `flush`, `drop_cache` |
| `bitmap.py` | `find_free`, `set`, `clear` auf einem `bytearray` |
| `meta.py` | Superblock, Bitmap und Inodes frisch von der Disk lesen (mit CRC-Retry) |
| `journal.py` | `Journal.transaction()` als Context-Manager, commit → checkpoint, `recover()` |
| `coord.py` | `EtcdCoordinator` (etcd-JSON-API mit `requests`), `LocalCoordinator` für Tests |
| `coord_pve.py` | `PveCoordinator` über `/etc/pve`, `QuorumWatcher`, `read_members`, `atomic_write_json` |
| `fs.py` | `FileSystem`: die ganze Logik. Weiß nichts von FUSE und HTTP |
| `fuse_adapter.py` | mfusepy-Callbacks → `FileSystem`, Exceptions → errno |
| `mkfs.py`, `fsck.py`, `dump.py` | CLI-Werkzeuge |
| `__main__.py` | `shfs <befehl>` |

On-Disk-Layout (4-KiB-Blöcke, Extent 0 = Metadaten):

```
Block 0            Superblock (magic SHFS0001, UUID, Geometrie)
Block 1-1024       Journal: Header, Deskriptor, bis zu 1022 Blockabbilder
Block 1025-1280    Allocation-Bitmap, 1 Bit pro 128-MiB-Extent
Block 2048-6143    Inode-Tabelle, 4096 Inodes à 4 KiB (Name steht im Inode)
ab Extent 1        Daten
```

etcd-Keys unter `/shfs/<fs_uuid>/`: `hosts/<host_id>`, `meta-lock`,
`files/<ino>/writer`, `files/<ino>/readers/<host_id>` – alle an der Lease des Hosts
(TTL 10 s, Keepalive alle 3 s, Selbst-Fencing nach 7 s ohne Keepalive).

## Tests

```bash
.venv/bin/pytest -q                 # Unit- und Crash-Tests, etcd-Tests werden übersprungen
lab/run-integration.sh pytest -q    # alle Tests im Container, inkl. etcd
lab/run-integration.sh              # FUSE: qemu-img, dd, EBUSY-Regeln, kill -9 (Milestone 4+5)
lab/lease-loss.sh                   # zwei Container, einer verliert etcd (Milestone 7, simuliert)
lab/run-integration.sh lab/pve-integration.sh   # FUSE mit --coord pve und simuliertem /etc/pve
```

Die `lab/`-Skripte brauchen Docker; FUSE läuft dort im Container
(`--device /dev/fuse --cap-add SYS_ADMIN`), etcd in einem eigenen Container im Netz
`shfs-net`.

| Milestone | Stand | Nachweis |
|---|---|---|
| 1 layout, mkfs, dump | fertig | `tests/test_layout.py` |
| 2 Ein Host, Thin Provisioning | fertig | `tests/test_fs.py` (1 GiB = 8 Extents, Löcher lesen Nullen) |
| 3 Journal und Crash-Tests | fertig | `tests/test_crash.py` (5 Operationen × 3 Crash-Punkte, danach fsck sauber) |
| 4 FUSE-Adapter | fertig | `lab/integration.sh` (`qemu-img create -f qcow2`, `dd`) |
| 5 etcd, zwei Daemons | fertig | `lab/integration.sh`, `tests/test_etcd.py` (EBUSY, zwei Reader, Locks nach ~10 s frei) |
| 6 Echte Hosts über iSCSI | Anleitung unten | braucht echte Maschinen |
| 7 Lease-Verlust | simuliert | `lab/lease-loss.sh` (Netz-Trennung statt iptables) |

## VMs mit Alpine Linux auf SHFS betreiben

1. SHFS mounten wie oben beschrieben:

        shfs mount /tmp/lun.img /mnt/a --etcd http://127.0.0.1:2379 --host-id a &

2. VM-Image erzeugen:

        qemu-img create -f qcow2 /mnt/a/image.qcow2

3. [Alpine runterladen](https://alpinelinux.org/downloads/), z.B. die "Virtual"-Variante.

4. KVM mit dem ISO-Image starten:

        qemu-system-x86_64 -enable-kvm -m 1024 -cpu host \
          -cdrom ~/Downloads/alpine-virt-3.25.1-x86_64.iso \
          -drive file=/mnt/a/image.qcow2,if=virtio \
          -boot d -nographic

    Logge dich als `root` ein und starte `setup-alpine` um Alpine auf der Festplatte zu installieren.

5. Beende die VM und starte sie von der Disk neu, ohne das ISO-Image:

        qemu-system-x86_64 -enable-kvm -m 1024 -cpu host \
          -drive file=/mnt/a/image.qcow2,if=virtio \
          -boot d -nographic

6. Schau im SHFS Dump nach, ob das Image Extents allokiert:

        Inode-Tabelle: 3 Dateien von 4096 Slots
            ino  gen mode       uid:gid           size  ext  mtime                name / extents
              0    1 -rw-r--r-- 1000:1000   1216806912   10  2026-12-15 21:15:07  image.qcow2
                                                                                  -> 1, 17-25

Viel Spaß mit deinem lokalen Alpine :)

## Lab mit echten Hosts (Milestone 6 und 7)

Target-Host (LIO) mit einer 100-GiB-LUN und etcd:

```bash
targetcli /backstores/fileio create shfs /srv/shfs.img 100G sparse=true
targetcli /iscsi create iqn.2026-12.lab:shfs
targetcli /iscsi/iqn.2026-12.lab:shfs/tpg1/luns create /backstores/fileio/shfs
targetcli /iscsi/iqn.2026-12.lab:shfs/tpg1 set attribute generate_node_acls=1 demo_mode_write_protect=0
targetcli saveconfig
docker run -d --name etcd --restart=always -p 2379:2379 gcr.io/etcd-development/etcd:v3.5.17 \
    /usr/local/bin/etcd --listen-client-urls http://0.0.0.0:2379 --advertise-client-urls http://TARGET:2379
```

Jeder Initiator (open-iscsi):

```bash
iscsiadm -m discovery -t sendtargets -p TARGET
iscsiadm -m node -T iqn.2026-12.lab:shfs -p TARGET --login
DEV=/dev/disk/by-path/ip-TARGET:3260-iscsi-iqn.2026-12.lab:shfs-lun-0
shfs mkfs $DEV                                   # nur einmal, auf einem Host!
shfs mount $DEV /var/lib/shfs --etcd http://TARGET:2379 --host-id $(hostname) --allow-other
```

Milestone 6: Auf Host A eine VM von `/var/lib/shfs/vm01.qcow2` booten
(`qemu-system-x86_64 -drive file=/var/lib/shfs/vm01.qcow2,cache=none …`); auf Host B
schlägt der Start mit EBUSY fehl, während B eigene Images anlegt.
Milestone 7: `iptables -A OUTPUT -p tcp --dport 2379 -j DROP` auf Host A, dann übernimmt
Host B das Image nach etwa 10 s; anschließend `shfs fsck --etcd …`.

## Proxmox VE statt etcd

Auf den Nodes eines PVE-Clusters braucht SHFS kein etcd. `--coord pve` koordiniert über
das Cluster-Dateisystem pmxcfs, Split-Brain verhindert das Quorum des Clusters.
Voraussetzungen: mindestens 3 Nodes (oder 2 plus QDevice), dieselbe LUN auf allen Nodes,
der Daemon läuft als root.

```bash
shfs mount $DEV /var/lib/shfs --coord pve --allow-other   # auf jedem Node
shfs fsck $DEV --coord pve                                # online, neben laufenden Daemons
```

Was in `/etc/pve` liegt:

```
/etc/pve/priv/lock/shfs-<uuid>-meta/    Meta-Lock (mkdir, verfällt in pmxcfs nach 120 s)
/etc/pve/priv/shfs/<uuid>/mounts/<node>.json   wer gemountet hat (PID, Boot-ID, Zeit)
/etc/pve/priv/shfs/<uuid>/locks/<ino>.json     {"generation": 7, "writer": "pve2", "readers": {}}
```

Der Daemon liest `.members` jede Sekunde. Sieht er 4 s lang kein Quorum, fenced er sich
selbst, und alle Handles liefern EIO. Ist ein Node 30 s ununterbrochen offline, räumen
die anderen seine Einträge ab, beim nächsten `open` der Datei oder im Hintergrund alle
60 s. Das Meta-Lock wird jede Sekunde neu versucht, nach 30 s gibt es EAGAIN. Hält ein
Daemon das Meta-Lock seit 45 s, beginnt er keinen Journal-Commit mehr.

| PVE-Meilenstein | Stand | Nachweis |
|---|---|---|
| 1 PveCoordinator gegen simuliertes Verzeichnis | fertig | `tests/test_pve.py` (alle Lock-Tests der etcd-Variante, Generation, Aufräumen, Fencing, Zeitwächter) |
| 1+ FUSE mit zwei simulierten Nodes | fertig | `lab/pve-integration.sh` (EBUSY, EIO nach ≤ 4 s, Übernahme nach 30 s) |
| 2 Nested-PVE-Lab mit 3 Nodes und iSCSI | Anleitung unten | braucht einen PVE-Cluster |
| 3 Netztrennung per iptables | Anleitung unten | braucht einen PVE-Cluster |
| 4 Absturz mit gehaltenem Meta-Lock | Anleitung unten | braucht pmxcfs (Verfall nach 120 s) |

Die Simulation gibt jedem Node ein eigenes Verzeichnis mit eigener `.members` und einem
Symlink `priv` auf ein gemeinsames Verzeichnis, wie auf einem echten Cluster. Nicht
simulierbar: der Verfall des Meta-Locks nach 120 s und ein read-only `/etc/pve` ohne Quorum.

Lab mit echtem Cluster: drei PVE-VMs zu einem Cluster verbinden (`pvecm create lab`,
`pvecm add …`), auf jedem Node dieselbe iSCSI-LUN einbinden (wie im Lab unten), einmal
`shfs mkfs $DEV`, dann auf jedem Node `shfs mount $DEV /var/lib/shfs --coord pve`.
Zuerst `cat /etc/pve/.members` mit dem in `read_members()` angenommenen Format vergleichen.
Meilenstein 2: zweites schreibendes `open` auf einem anderen Node gibt EBUSY.
Meilenstein 3: auf pve3 `iptables -A INPUT -p udp --dport 5405:5412 -j DROP` und dasselbe
für OUTPUT; pve3 liefert nach höchstens 4 s EIO, pve1 öffnet das Image nach etwa 30 s,
danach `shfs fsck --coord pve`. Meilenstein 4: auf einem Node mit
`SHFS_CRASH_AT=after_commit` eine Datei anlegen; ein anderer Node bekommt das Meta-Lock
nach spätestens 120 s, und `recover()` spielt das Journal ein (im Log: `journal: recover`).

## Interpretationen und Abweichungen von der Spec

* **Bitmap-Blöcke ohne CRC.** Die Spec verlangt eine CRC für jeden Metadatenblock, aber
  auch 8,4 Mio. Extents in 1 MiB Bitmap – beides zusammen passt nicht. Die Bitmap-Blöcke
  sind deshalb reine Bits; geschützt sind sie über die CRC der Journal-Transaktion, durch
  die jede Änderung läuft. Superblock, Inodes und Journal-Header tragen eine CRC.
* **Ein Inode im RAM pro Datei und Host, nicht pro Handle.** Mehrere lokale Handles einer
  Datei teilen sich ein `OpenFile`, sonst liefen ihre Größen auseinander. Die Handles
  zählen mit; das etcd-Lock fällt beim letzten `release`.
* **Leerer Inode-Slot = Nullblock.** mkfs nullt die Inode-Tabelle; ein Nullblock gilt als
  nie benutzter Slot mit `generation 0`. Nach `unlink` bleibt der Slot mit Magic, CRC und
  `generation` stehen, nur `USED` ist gelöscht.
* **`zero_extent` auf Image-Dateien** stanzt ein Loch (`FALLOC_FL_PUNCH_HOLE`), damit das
  Image sparse bleibt; auf Blockdevices wird `BLKZEROOUT` benutzt.
* **Verkleinern per `truncate`** nullt zusätzlich den Rest des angeschnittenen Extents,
  sonst tauchten alte Daten beim nächsten Vergrößern wieder auf.
* **Epochen statt nur `fenced`.** Jede neue Lease erhöht eine Epoche; Handles aus einer
  alten Epoche liefern dauerhaft EIO, neue `open`-Aufrufe gehen nach der
  Neu-Registrierung wieder. Lock-Keys werden nur gelöscht, wenn ihre `create_revision`
  noch die eigene ist – so löscht ein Host nie einen fremden oder neueren Key.
* **Upgrade von Lesen auf Schreiben.** Die Spec sagt EBUSY, aber QEMU öffnet ein Image
  erst read-only und dann, bei noch offenem ersten Deskriptor, mit `O_RDWR` – jeder
  VM-Start scheiterte daran. Hält nur dieser Host Reader-Locks, holt `open` das
  Writer-Lock, während das Reader-Lock noch gilt, und gibt erst danach das Reader-Lock
  frei; es gibt also keinen Moment ohne Lock. Liest ein anderer Host, bleibt es bei
  EBUSY. Zurückgestuft wird nicht: Das Writer-Lock fällt erst mit dem letzten Handle.
* **Unterverzeichnisse ohne Verzeichniseinträge.** Die Spec kennt nur `/`. Jeder Inode
  speichert seinen vollen Pfad als Namen (`images/100/vm-100-disk-0.qcow2`), ein
  Verzeichnis ist ein Inode mit `S_IFDIR` und ohne Extents; `readdir` filtert die
  Inode-Tabelle nach Präfix. Das On-Disk-Format bleibt gleich. `create`, `mkdir` und
  `rename` prüfen das Elternverzeichnis unter dem Meta-Lock, `rmdir` gibt ENOTEMPTY,
  solange ein Name mit `<dir>/` beginnt. Ein Verzeichnis umbenennen gibt EXDEV; `mv`
  kopiert dann und löscht das Original. Die 255 Byte gelten für den ganzen Pfad, und
  jedes Verzeichnis belegt einen der 4096 Inodes. `fsck` meldet Namen, deren
  Elternverzeichnis fehlt. Ein Daemon älterer Version zeigt `a/b` als kaputten Namen
  in `/`, also alle Hosts gemeinsam aktualisieren.
* **`chmod`, `chown`, `utimens`** sind zusätzlich implementiert (brauchen das Writer-Lock),
  weil `cp`, `touch` & Co. sie aufrufen.
* **Unmount widerruft die Lease**, damit alle Locks sofort frei sind und nicht erst nach
  10 s.
* Eine `host_id`, die in etcd schon registriert ist, wird beim Mount abgelehnt.

PveCoordinator:

* **`lock_file` bekommt die Inode-Generation.** Eine Lock-Datei mit kleinerer
  Generation gehört zu einer gelöschten Datei und wird überschrieben (Spec). Eine mit
  größerer Generation heißt, dass die nachgeschlagene Datei gelöscht wurde; dann gibt es
  ENOENT statt die Einträge der neuen Datei anzufassen.
* **Zeitwächter nur vor dem Commit.** Das Journal ruft vor jedem Commit
  `coord.check_meta_lock()` auf. Nach dem Commit wird die Transaktion immer zu Ende
  geführt, sonst wiche der Stand im RAM von dem ab, was `recover()` später einspielt.
* **Offline-Zeit zählt nur bei eigenem Quorum.** Ohne Quorum zeigt `.members` die
  anderen Nodes als offline, obwohl man selbst abgeschnitten ist. Diese Zeit zählt
  nicht, sonst würde ein Node nach der Rückkehr fremde Locks sofort abräumen.
* **Zwei Hintergrund-Threads.** Der `QuorumWatcher` liest nur `.members`; Neu-Registrieren
  und Aufräumen laufen in einem zweiten Thread, weil sie bis zu 30 s auf das Meta-Lock
  warten können und der Watcher in der Zeit sonst ein Fencing auslösen würde.
* **Zweiter Daemon auf demselben Node** wird abgelehnt, wenn `mounts/<node>.json` aus
  dem aktuellen Boot stammt und die PID noch lebt.
* **`fsck --coord pve`** holt nur das Meta-Lock und registriert sich nicht, damit es die
  Einträge eines Daemons auf demselben Node nicht abräumt.
* **Ohne `cluster`-Eintrag in `.members`** (Einzel-Node ohne Cluster) gilt der Node als
  nicht quorate, der Mount schlägt fehl.
* **Zweistufige Allokation** aus der Spec ist nicht umgesetzt; der Zeitwächter fängt
  langsames Nullen ab.

## Bekannte Lücken

* **Selbst-Fencing ist kein echtes Fencing** (siehe Spec): ein hängender Prozess, I/Os in
  der iSCSI-Queue oder unterschiedlich schnelle Uhren können nach Ablauf der Lease noch
  schreiben. Abhilfe wären SCSI-3 Persistent Reservations, STONITH oder Fencing-Tokens.
* **`release` ist in FUSE asynchron.** `close()` kehrt zurück, bevor der Daemon das Lock
  freigibt; ein `open` auf einem anderen Host direkt danach kann kurz EBUSY sehen.
* Ein globales Meta-Lock und ein Lock pro Daemon: Performance ist ausdrücklich kein Ziel.
* Die Dateigröße eines Writers steht bis `fsync`/`release`/Allokation nur im RAM; andere
  Hosts sehen in `ls -l` evtl. eine ältere Größe, nach einem Absturz bleibt die zuletzt
  gespeicherte stehen.
* Maximal 4096 Dateien und Verzeichnisse und 112 GiB pro Datei, kein Rename über eine
  bestehende Datei (EEXIST), Verzeichnisse umbenennen nur per Kopie (EXDEV).
* **PVE: abgestürzter Daemon auf gesundem Node.** Die anderen räumen nur Einträge von
  Nodes ab, die offline sind. Stürzt nur der Daemon ab, bleiben seine Locks stehen, bis
  er auf diesem Node neu mountet. Bei etcd wären sie nach 10 s weg.
* **PVE: nicht am echten Cluster getestet.** Das Format von `.members`, `rename` in
  pmxcfs und das Verhalten von `utime(0, 0)` stammen aus der Spec und den PVE-Quellen.

## Erweiterungen für danach

Per-Host-Journale, Allocation Groups, On-Disk-Locking per SCSI COMPARE AND WRITE
(die Schnittstelle von `coord.py` bliebe gleich), echtes Fencing mit SCSI-3 PR,
Indirect-Extents für Dateien über 112 GiB, Lock-Übergabe für Live-Migration.
