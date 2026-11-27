# A0-01 results

- Date (UTC): 2026-11-25T14:15:13Z
- Host: Ubuntu 24.04 LTS, kernel 6.8.0-31-generic, 2 vCPU, 961 MiB RAM
- Xray requested: v26.10.31, REALITY target: www.microsoft.com:443
- Test-only exception: freedom finalRules allow 127.0.0.1:18080 (Xray blocks private/loopback targets from VLESS inbounds by default)
- Zip SHA-256: `e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214`; .dgst file says: `e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214`; operator-supplied: `e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214`
- `xray version`: Xray 26.10.31 (Xray, Penetrates Everything.) a4a3dff (go1.27.3 linux/amd64)
- x25519 output field names: PrivateKey; Password (PublicKey); Hash32; 
- `run -test` server.json: ok
- `run -test` client-u_alice.json: ok
- `run -test` client-u_bob.json: ok

## Results

| Test | Result |
|---|---|
| T1 server start → port ready / then alice connects | 87 ms / 6335 ms |
| T1b bob (not in config) is refused | yes |
| T2 add bob via `api adu` → first success | 100 ms total, 74 ms after command; server PID unchanged: yes |
| T5 downlink counter for 20 971 520 B payload | 20971726 B (ratio 1.0) |
| T3 remove bob via `api rmu` → first refused new connection | 71 ms after command (96 ms total) |
| T9 re-add bob after removal | 69 ms |
| T4 remove alice during active download | new connections refused after 90 ms; active download bytes: +5s 1 +15s 1 +30s 1 (1 = still transferring) |
| T8 add 100 users in one `api adu` | 82 ms; RSS of server: 36 MiB |
| T7 restart → port ready / alice (removed via API in T4, still in the config file) connects again | 75 ms / 6314 ms — if a number: API removal is not persistent, the agent must regenerate the config before any restart |
| T6a bob (added via API) after restart | gone — must be re-applied by the agent |
| T6b bob downlink counter after restart | 0 |

Logs: `~/mimas-a0-01/log`. Config files in `~/mimas-a0-01/cfg` contain private keys — do not share them.
