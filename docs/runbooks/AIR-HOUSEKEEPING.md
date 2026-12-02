# Air housekeeping (#52)

Code: `scripts/air_housekeeping.py`. Every step below is the owner's; nothing here is installed by a merge.

1. Dry runs (change nothing):
   `python3 -B scripts/air_housekeeping.py rotate-log`,
   `python3 -B scripts/air_housekeeping.py sync-db --dest <studio>:<path the nightly's CORTADOS_ROUTER_DB_EXTRA names>`,
   `python3 -B scripts/air_housekeeping.py audit`.
2. Log rotation: the provider's stdout must be open in append mode (`lsof +fg -a -p <provider pid> -d 1` shows `AP`; it
   did on 2026-12-02). Fill in `__REPO__` / `__HOME__` in `integrations/launchd/com.cortados.provider-log-rotate.plist`, copy
   it to `~/Library/LaunchAgents/` and `launchctl bootstrap gui/$(id -u)` it. No provider restart. Rotated over 20 MiB, five
   archives `provider.out.1` to `.5`, mode 0600. A line written in the instant between the last copy and the truncate can
   be lost; that is accepted for this diagnostic log (router.db and child-tasks.jsonl are never touched).
3. router.db sync: a job on another machine already snapshots it (`~/.cortados/.router-air-snapshot.db`, seen refreshed
   at 17:38 and 17:54 on 2026-12-02) and s1/nightly.sh reports a stale Studio copy. The template
   `com.cortados.router-db-sync.plist` replaces that relay with a direct Air-to-Studio send. Retire the relay first, then
   fill in the destination (key-based ssh needed: `BatchMode`) and bootstrap it. Check: the Studio copy's mtime follows
   within 15 minutes and the nightly logs `synced router db ... fresh`.
4. Leftovers: `audit` names an HF cache or MLX venv and never deletes. On 2026-12-02 neither was present on the Air.
