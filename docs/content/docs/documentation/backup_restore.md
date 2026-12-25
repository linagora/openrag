---
title: How to backup or restore OpenRag partition/data ?
---

# How to backup partitions?

> Storage layout (host paths vs. named volumes) and migrating data between storage modes are documented in [Deploying OpenRAG on OpenShift](/openrag/documentation/openshift_deployment/).

A backup file holds the documents of every partition it exports, so it is created readable and
writable by its owner only:

- The commands below run as root in the container, and give the file to the owner of the backup
  folder (`/my-backup-dir` or `~/backup`). **Create that folder yourself before the first
  backup:** if it doesn't exist, Docker creates it owned by root, and only root can read the
  backups in it.
- If the owner can't be changed (for example on an NFS share with root squashing), the backup
  stops and leaves no file.
- Run as another user, the file belongs to that user.
- With `--output -`, the backup goes to standard output, and the permissions are those of the file
  you redirect it to.

## Backup one partition

:::caution
It's better to stop `openrag-cpu` (or `openrag`) service before starting backup.
:::

```bash
docker compose --env-file .env \
    run \
    --build \
    --rm \
    -v /my-backup-dir/:/backup:rw \
    --entrypoint "bash /app/scripts/entrypoint-backup.sh ${PARTITION_NAME}" \
    openrag-cpu

```

:::info
By default backup script creates plan text uncomressed file. To make things faster you can use multithread compressor the following way:
```bash
docker compose --env-file .env \
    run \
    --build \
    --rm \
    -v /my-backup-dir/:/backup:rw \
    --entrypoint "bash /app/scripts/entrypoint-backup-mt.sh ${PARTITION_NAME}" \
    openrag-cpu
```
:::


## Backup all partitions

```bash
docker compose --env-file .env \
  run --build --rm \
  -v ~/backup:/backup:rw \
  --entrypoint "uv run /app/scripts/backup.py -o /backup/test.openrag" \
  openrag

# Use --include-only to specify the partitions to back up.
```

# How to backup partitions?
## How to restore OpenRag partition ?

Start with dry run to ensure the backup file is correct:

```bash
docker compose --env-file .env \
    run \
    --build \
    --rm \
    -v /my-backup-dir/:/backup:ro \
    --entrypoint "bash /app/scripts/entrypoint-restore-dry-run.sh backup-file-without-path parition-name" \
    openrag-cpu
```
Backup files are expected to be in `/my-backup-dir/`. If the dry run is successful, run the following script to insert the data :

```bash
docker compose --env-file .env \
    run \
    --build \
    --rm \
    -v /my-backup-dir/:/backup:ro \
    --entrypoint "bash /app/scripts/entrypoint-restore.sh backup-file-without-path parition-name" \
    openrag-cpu
```

## Restore all partitions

```bash
docker compose --env-file .env \
  run --build --rm \
  -v ~/backup:/backup:rw \
  --entrypoint "uv run /app/scripts/restore.py /backup/test.openrag"\
  openrag

# Use --include-only to specify the partitions to restore.
```

## If a restore is interrupted

A restore adds the documents first, then their chunks. If it stops part way, for example because a
service went down, the partitions it created are incomplete, and running it again is refused because
they already exist. Delete each partition that restore created
(`DELETE /partition/{partition}`), then run the restore again.

The indexing times are set last, in one transaction, once all the chunks are in. The restore logs the
time of each file just before, at the `INFO` level, so run it with `LOG_LEVEL=INFO` (the default) or
`DEBUG`. If that step fails, none of these times is written, and the log has the time each file should
have.

:::caution
A backup does not contain the uploaded original files. With `FILE_FENCES=postgres`, deleting a
partition also deletes, in the background, the originals its files name, and restoring again does not
bring them back. If the upload store holds those originals, copy them somewhere else before deleting
the partition, and put them back once the restore is done. The cleanup may still be running then, so
keep your copy until you have checked that the originals stay in the store.
:::

# Backup dump format

Backups are stored in plain text, with optional xz compression. A backup file consists of multiple sections separated by an empty line.

Each section begins with a single header line, followed by one or more non-empty content lines. Every content line is in JSON format.

There are two types of sections:

* `rdb` – Multiple sections are possible (one section per partition). The first line of an `rdb` section specifies the partition. Each subsequent line represents a single document.
* `vdb` – A single section covering all partitions. One line per chunk.

All `rdb` sections must appear before the `vdb` section.

Each document line carries `_openrag_indexed_at`, the time the file was indexed, which the restore
gives back to the file. Keys are sorted: it comes before every key that starts with a lowercase letter,
and after those that start with an uppercase letter or a digit.

### Backups made without the indexing time

A backup made by an older release has no `_openrag_indexed_at`. The restore then dates each file from
its chunks: the newest time among the chunks marked with an indexing task, or the newest time of all
its chunks if none is marked. A file whose chunks carry no usable time keeps the time of the restore.

If the chunks of a file were indexed at more than one time, the restore logs a warning with every
time found and the one it chose. Index the file again if that is not the version you expect. A dry run
logs the same warnings, and ends with the number of files that would be dated from their chunks and
the number that would keep the restore time.

Example:

```txt
rdb
{"created": "2025-07-28T16:20:43.144796", "name": "frwiki-nocontext"}
{"_openrag_indexed_at": "2025-07-28T16:20:39.612784+00:00", "created_at": "2025-07-28T16:20:39.612784", "file_id": "10", "file_size": "13.57 KB", "filename": "Algorithmique.txt", "revid": "2962", "source": "/app/data/Algorithmique.txt", "title": "Algorithmique", "url": "https://fr.wikipedia.org/wiki?curid=10"}
{"_openrag_indexed_at": "2025-07-28T16:20:40.948772+00:00", "created_at": "2025-07-28T16:20:40.948772", "file_id": "100", "file_size": "3.79 KB", "filename": "Atoum.txt", "revid": "734387", "source": "/app/data/Atoum.txt", "title": "Atoum", "url": "https://fr.wikipedia.org/wiki?curid=100"}
...

rdb
{"created": "2025-07-10T16:51:25.466016", "name": "enwiki-markdown_splitter-nocontext"}
{"_openrag_indexed_at": "2025-07-10T16:51:40.416456+00:00", "created_at": "2025-07-10T16:51:40.416456", "file_id": "1000", "file_size": "42.03 KB", "filename": "Hercule Poirot.txt", "revid": "25695884", "source": "/app/data/Hercule Poirot.txt", "title": "Hercule Poirot", "url": "https://en.wikipedia.org/wiki?curid=1000"}
{"_openrag_indexed_at": "2025-07-10T17:00:02.038049+00:00", "created_at": "2025-07-10T17:00:02.038049", "file_id": "10000", "file_size": "220.00 B", "filename": "Eiffel.txt", "revid": "5229428", "source": "/app/data/Eiffel.txt", "title": "Eiffel", "url": "https://en.wikipedia.org/wiki?curid=10000"}
...

vdb
{"created_at": "2025-07-28T16:20:39.680783", "file_id": "7", "file_size": "11.01 KB", "filename": "Algèbre linéaire.txt", "page": 1, "partition": "frwiki-nocontext", "revid": "2523928", "source": "/app/data/Algèbre linéaire.txt", "text": "L’algèbre linéaire est ...", "title": "Algèbre linéaire", "url": "https://fr.wikipedia.org/wiki?curid=7", "vector": [0.00012493133544921875, -0.052978515625, ...]}
{"created_at": "2025-07-28T16:20:39.680783", "file_id": "7", "file_size": "11.01 KB", "filename": "Algèbre linéaire.txt", "page": 1, "partition": "frwiki-nocontext", "revid": "2523928", "source": "/app/data/Algèbre linéaire.txt", "text": "Ce n'est qu'au XIXsiècle que ...", "title": "Algèbre linéaire", "url": "https://fr.wikipedia.org/wiki?curid=7", "vector": [-0.0206298828125, -0.09765625, ...]}
...
```
