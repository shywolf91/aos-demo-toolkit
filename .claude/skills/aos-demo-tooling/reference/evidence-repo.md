# Evidence repository schema (v1)

Content-addressed by the SHA-256 of the **uncompressed, anonymized** `.demo` bytes.

## manifest.json

```jsonc
{
  "schema": "aos-evidence/1",
  "clips": [
    {
      "id": "3f9a…c1",                       // sha256 hex of anonymized .demo
      "path": "clips/3f/3f9a…c1.demo.zst",
      "source": {
        "kind": "client" | "server",          // who recorded it
        "origin_sha256": "…",                  // hash of the untrimmed original
        "server_tag": "redacted-or-name",
        "recorded_at": "2026-11-02T10:09:29Z",
        "aos_version": 3
      },
      "window": {"t_start": 812.4, "t_end": 842.4},   // in original demo time
      "map": {"name": "EgyptBabel", "vxl_sha256": "…"},
      "subjects": [ {"pid": 7, "alias": "Player07"} ],  // anonymized
      "tick_hz_median": 30.1,
      "has_hit_sidecar": true,
      "sidecar": "sidecars/3f9a…c1.meta.json",
      "anonymized": true,
      "chat_stripped": true,
      "created_by": "aos_trim 0.1.0",
      "created_at": "2026-12-08T12:00:00Z"
    }
  ]
}
```

## labels.json

Several labels per clip are allowed, and they are never overwritten: they're append-only.

```jsonc
{
  "schema": "aos-labels/1",
  "labels": [
    {
      "clip_id": "3f9a…c1",
      "subject_pid": 7,
      "label": "aimbot" | "soft_aim" | "wallhack" | "speedhack" | "fly" | "noclip"
               | "rapid_fire" | "grief" | "clean" | "uncertain",
      "confidence": 0.9,                      // labeller's own confidence
      "labeller": {"kind": "human" | "model", "id": "staff-alias-or-model-name"},
      "evidence": [ {"t": 14.2, "note": "180° snap onto head 1 tick before kill"} ],
      "verdict_source": "ban_record" | "staff_review" | "heuristic",
      "created_at": "2026-12-08T12:00:00Z"
    }
  ]
}
```

## Rules

- `clean` labels matter as much as cheat labels: sample negatives from the same servers and time windows.
- Split train/val/test **by subject and by match**, never by clip. Otherwise one cheater leaks across splits.
- Never store real names, IPs, or Checkbot ban DB rows here. Link to a ban only by an opaque case ID.
