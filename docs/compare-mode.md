# Compare searches with Kensaku

AutoFind can send the same text query to its own index and to a local Kensaku
index at the same time. Open Settings (the gear icon), then choose **Compare with Kensaku**.
The option is hidden when no verified local installation is detected. It is
enabled only when AutoFind can find both `kensaku-cli` and a Kensaku
data directory containing an index. The Kensaku desktop app by itself may not
include the CLI needed by this integration.

When comparison is enabled, AutoFind starts `kensaku-cli serve` on a loopback
port and sends searches to it. Turning comparison off stops only the server
process started by that AutoFind session. Both searches are read-only; they do
not import or rewrite either search index. Kensaku may create its local
`http.token` file when its HTTP server starts.

The two columns show up to 12 results each. Displayed milliseconds measure the
browser's request/response time through the local AutoFind API. Kensaku's
measurement includes the extra local bridge request, so use the numbers as an
interactive comparison rather than a benchmark of engine-only execution time.
Each column updates as soon as its request finishes. AutoFind uses its usual
ranking and grouping with a smaller response for comparison, and leaves
recent search history untouched during the comparison.
AutoFind comparison searches use the shared text query and do not apply the
regular search screen's type, folder, date, or sort filters.

If the button is disabled, its tooltip says whether the Kensaku CLI or index
could not be found. Set `KENSAKU_CLI` or `KENSAKU_DATA_DIR` before starting
AutoFind to point the bridge at a nonstandard installation.
