# S1 scorer token rotation (#82)

Code: `scripts/rotate_s1_token.py`; its header lists every place the token is read. The owner is present for `--apply`.

1. On each host (`studio`, `air`, `pro`), review the dry run: `python3 -B scripts/rotate_s1_token.py <host>`. The Pro needs
   `--old-token-file` (0600). `REFUSED` names what is not covered; fix that first. A gate token is a different credential:
   `own token (left alone)` is the expected line.
2. Make one new token in a 0600 file, and copy it to each host over ssh (never on a command line):
   `(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/s1-token.new)`
3. Between S1 cycles, run on the Studio, then at once on the Air and the Pro:
   `python3 -B scripts/rotate_s1_token.py <host> --new-token-file ~/s1-token.new --apply --owner-present`
   then restart what it prints. An env change in a plist needs `launchctl bootout` + `bootstrap`; `kickstart` keeps the
   old environment. Until every client restarts, its S1 calls get 401 and the router runs degraded.
4. Check: `/score` with the new token answers 200 and with the old one 401; the provider's next decision is scored; the
   s1-continuous log shows no 401.
5. Partial run: rerun with `--old-token-file`; finished places show `already new`. Rollback: swap the two token files.
6. Delete the token files. The dry run lists backups that still hold the old token; they are useless once it is dead.
