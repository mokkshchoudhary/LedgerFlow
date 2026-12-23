# Back up and restore

Run the commands in PowerShell from the project folder. The release must be running.

## Save a backup

```powershell
uv run python scripts/backup.py --out backups
```

The release is unavailable for about half a minute:

1. The dashboard stops. The API keeps running, because it receives the callbacks that open work needs.
2. The script waits until every operation has a final result, every event is published and every callback is delivered.
   Then it stops the API and looks again. If a new order arrived in that moment, it starts the API and waits once more.
3. It stops the background services, saves both databases and starts everything again.

If work is still open after two minutes, nothing is saved, the release starts again and the message lists what was left. See
[aged-unknown-result.md](aged-unknown-result.md). `--wait-seconds 300` waits longer.

A backup holds `ledgerflow.dump`, `processor.dump` and `manifest.json` with checksums, migration versions, the number of rows per
table and the balance of every account. **Treat the folder as private**: the dumps contain password hashes. Git ignores
`backups/`.

## Prove that it can be restored

```powershell
uv run python scripts/restore_check.py --from backups/20261222T220053Z
```

This starts a second Compose project with a random name, `ledgerflow-restore-…`, which has its own empty database and volume. It restores
both dumps and then checks:

- the restored rows, balances and migration versions equal the manifest;
- `ledgerflow verify` finds no broken rule, signed in as the application, so roles and permissions also work;
- every operation exists on both sides with the same merchant, type, amount and status.

The temporary project and its volume are removed afterwards. The running release is not touched. Exit code 1 means a
difference, which the report names. `of_other_callers` counts simulator operations of merchants that this application never
had, for example from direct tests of the simulator.

## RabbitMQ is not in the backup

Messages are only work to do; the databases hold the facts. After the loss of the broker:

- An event that was not yet published is still in the outbox. The relay publishes it.
- An event that was published but not processed left an operation without a final result. The scheduler asks the processor
  for the result.
- A message that arrives twice has no second effect.

A backup is taken when none of these exist.

## Replace the data of the release

This deletes the current data. Save a backup first, and check the backup that you want to restore.

```powershell
docker compose stop web api relay worker scheduler processor
$from = "backups\20261222T220053Z"
foreach ($name in "ledgerflow", "processor") {
    cmd /c "docker compose exec -T db pg_restore --clean --if-exists --exit-on-error --single-transaction -U postgres -d $name < $from\$name.dump"
    if ($LASTEXITCODE) { throw "The restore of $name failed." }
}
docker compose up -d --wait
docker compose exec -T api ledgerflow verify --json
```

Each database is restored in one transaction, so a failed restore leaves its old data in place. PowerShell 5.1 would damage
the binary file in a pipe, which is why `cmd` reads it. `docker compose up` also applies migrations that are newer than the
backup.

The dumps hold only hashes of the demo passwords. The passwords are in a file in the `demo-secrets` volume, which stays in
place when you restore on the same installation. For another installation, copy that file as well, and delete the copy
afterwards:

```powershell
# On the old installation
docker compose exec -T api cat /var/lib/ledgerflow/secrets/willow-demo-credentials.json | Out-File -Encoding ascii demo-credentials.json

# On the new installation, after the restore
cmd /c "docker compose exec -T api sh -c ""cat > /var/lib/ledgerflow/secrets/willow-demo-credentials.json"" < demo-credentials.json"
docker compose exec -T api ledgerflow bootstrap --demo
```

`bootstrap --demo` stops with an error if the file does not match the restored users. If the file is lost, the demo users
cannot sign in any more, because the application may not change a password. The books are not affected.
