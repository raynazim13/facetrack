# scripts/hybrid_evidence.ps1
# Saves evidence of the hybrid split (docs/HYBRID_DESIGN.md) into docs/hybrid-evidence/:
#   docker-ps.txt          running containers, images, ports and health
#   networks.txt           each network: internal flag and its member containers
#   networks-inspect.json  full docker network inspect output
#   isolation.txt          live reachability probes between zones
#   cloud-db-tables.txt    cloud-db tables and columns (no embedding or photo columns)
#   office-db-tables.txt   office-db tables, for comparison
#   crossed-events.log     every event that crossed office -> cloud, and every command cloud -> office
#
# Run from the project folder with the stack up (docker compose up -d):
#   powershell -ExecutionPolicy Bypass -File scripts\hybrid_evidence.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$out = Join-Path $root "docs\hybrid-evidence"
New-Item -ItemType Directory -Force $out | Out-Null
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss zzz"
$networks = @("facetrack-edge-net", "facetrack-cloud-net", "facetrack-link-net")

function Save($name, $lines) {
    $text = (@("# FaceTrack hybrid evidence, captured $stamp") + $lines) -join "`n"
    [System.IO.File]::WriteAllText((Join-Path $out $name), $text + "`n", (New-Object System.Text.UTF8Encoding $false))
    Write-Host "saved docs\hybrid-evidence\$name"
}

function Psql($container, $db, $sql) {
    $result = docker exec $container psql -U facetrack -d $db -tA -F " | " -c $sql
    if ($LASTEXITCODE -ne 0) { throw "psql failed on $container" }
    return $result
}

# 1. Containers
Save "docker-ps.txt" (docker ps --filter "name=office-" --filter "name=cloud-" --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}")

# 2. Networks
$summary = foreach ($n in $networks) {
    $internal = docker network inspect -f "{{.Internal}}" $n
    $members = docker network inspect -f "{{range .Containers}}{{.Name}} {{end}}" $n
    "$n  internal=$internal  members: $members"
}
Save "networks.txt" $summary
docker network inspect $networks | Set-Content -Encoding utf8 (Join-Path $out "networks-inspect.json")
Write-Host "saved docs\hybrid-evidence\networks-inspect.json"

# 3. Isolation probes (TCP connect from each container to each database)
$probe = "import socket`nfor h, p in [('office-db', 5432), ('cloud-db', 5432), ('cloud-api', 8443)]:`n    try:`n        socket.create_connection((h, p), timeout=3).close(); print(f'  {h}:{p} reachable')`n    except Exception as e:`n        print(f'  {h}:{p} blocked ({type(e).__name__})')"
$iso = @()
foreach ($c in @("cloud-api", "office-api")) {
    $iso += "from ${c}:"
    $iso += docker exec $c python -c $probe
}
foreach ($c in @("cloud-db", "cloud-backup")) {
    $iso += "from ${c}:"
    $iso += docker exec $c bash -c "timeout 3 bash -c '</dev/tcp/office-db/5432' 2>/dev/null && echo '  office-db:5432 reachable' || echo '  office-db:5432 blocked'"
}
$iso += "cloud-api environment has FERNET_KEY: " + [bool](docker exec cloud-api env | Select-String "^FERNET_KEY=")
Save "isolation.txt" $iso

# 4. Database schemas
$colsSql = "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
$cloudCols = Psql "cloud-db" "facetrack_cloud" $colsSql
$bad = $cloudCols | Where-Object { $_ -match "embedding|photo|image|template|frame|bytea" }
$badText = "none"; if ($bad) { $badText = $bad -join "; " }
Save "cloud-db-tables.txt" (@("tables:") + (Psql "cloud-db" "facetrack_cloud" "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY 1") +
    @("", "biometric-looking columns (embedding, photo, image, template, frame, bytea): $badText", "", "table | column | type") + $cloudCols)
Save "office-db-tables.txt" (@("tables:") + (Psql "office-db" "facetrack_office" "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY 1") +
    @("", "face_templates rows (Fernet-encrypted, stays on premise): " + (Psql "office-db" "facetrack_office" "SELECT count(*) FROM face_templates")))

# 5. What crossed between the zones (payloads only hold allow-listed fields)
$log = @("## Office -> cloud events, as received by the cloud (sync_inbox: received_at | payload)")
$log += Psql "cloud-db" "facetrack_cloud" "SELECT received_at, payload FROM sync_inbox ORDER BY received_at"
$log += @("", "## Cloud -> office commands (commands: id | created_at | payload)")
$log += Psql "cloud-db" "facetrack_cloud" "SELECT id, created_at, payload FROM commands ORDER BY id"
$log += @("", "## Office outbox (event_id | created_at | sent_at | attempts | last_error)")
$log += Psql "office-db" "facetrack_office" "SELECT event_id, created_at, coalesce(sent_at, 'NOT SENT YET'), attempts, coalesce(last_error, '') FROM outbox ORDER BY id"
$log += @("", "## Commands applied in the office (command_id | cloud_id | type | applied_at)")
$log += Psql "office-db" "facetrack_office" "SELECT command_id, cloud_id, type, applied_at FROM applied_commands ORDER BY cloud_id"
Save "crossed-events.log" $log
