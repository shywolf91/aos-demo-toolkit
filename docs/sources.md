# Sources

Status: ✅ read/verified · 📄 cited in the analysis PDF · ❓ not yet read

## Protocol and formats
- ✅ https://notaburner.mooo.com/masterlistarchive/clidoc_latest.html: "AoS 0.75.015 Canon Client Doc". **Preferred 0.75 reference**: ENet/aos:// transport, conventions (coordinates, physics, block gravity, raycasting, block action/line batching, quirks), disconnect codes, CP437, VXL format, master serverlist, packets 0–38. Covers 0.75 only; use the piqueserver pages below for 0.76 and extensions
- ✅ https://www.piqueserver.org/aosprotocol/ (index), `protocol075.html`, `extensions.html`: packet layouts, EP handshake, ExtInfo (60), extensions 192–194
- 📄 https://www.piqueserver.org/aosprotocol/mapformat.html: VXL spans (superseded by the client doc's VXL section)
- ✅ https://github.com/piqueserver/piqueserver/blob/master/pyspades/world_c.cpp: `cube_line` (BlockLine cells; ported verbatim to `aos_demo.vxl.cube_line`)
- ✅ https://github.com/BR-/aos_replay: local copy at `Downloads\aos_replay-master` (`record.py`, `playback.py`; Python 2 playback)
- 📄 https://github.com/siecvi/aos_replay: fork referenced by ZeroSpades
- ❓ pyspades/piqueserver source: `pyspades/loaders.pyx`, `contained.pyx`, `world.pyx` (movement constants), `vxl` (map generator, crc) at https://github.com/piqueserver/piqueserver

## Server-side recording
- ✅ https://github.com/VierEck/aos-stuff, `pique/StaffTools/replay.py`: in-server aos_replay recorder (hooks summarised in the `piqueserver-checkbot` skill)
- ✅ https://github.com/piqueserver/piqueserver-extras: has `scripts/record.py` and `scripts/playback.py` (contents ❓)
- ✅ https://docs.piqueserver.org/en/latest/included-scripts.html: aimbot2, analyze, blockinfo, badmin, ratio, memcheck, match
- 📄 https://aloha.pk/t/script-pique-pubovl-py-limbovl-py-hidden-spectators/23021: hidden spectators

## Clients with demo support
- 📄 IV of Spades (VierEck/openspades branch 4): https://aloha.pk/t/iv-of-spades/23639 and https://github.com/VierEck/openspades/tree/4 (`.demoz` container ❓)
- 📄 ZeroSpades: https://github.com/siecvi/zerospades (`--replay` CLI)
- 📄 OpenSpades with Staff Tools: https://aloha.pk/t/modified-openspades-clients-with-staff-tools/23406
- 📄 KyroSpades: https://github.com/Kyrope01/KyroSpades
- 📄 BetterSpades: https://github.com/xtreme8000/BetterSpades (upstream has no recorder; sByte's fork does)

## Local materials
- `Downloads\Ace of Spades Demo Analysis.pdf`: the master research report (36 citations)
- `Downloads\aos_master_technical_guide.md`, `aos_piqueserver_knowledge.md`, `aos_map*.md`, `aos_knowledge_pack.zip`: prior notes (❓ not yet reviewed)
- `Downloads\aoscam\`: unknown web-based tool (❓)
- `Downloads\cb3.7z`: Checkbot source (summarised in the skill; contains secrets)

## Open questions for the `aos-researcher` agent
1. IV of Spades `.demoz` container: zlib, gzip, or custom header?
2. The piqueserver-extras `record.py`: aos_replay-compatible? Which hooks?
3. What is extension 0xE8 (232) advertised by aloha servers?
4. The TC StateData per-territory layout.
5. The 0.76 MapStart CRC: over compressed or raw data?
6. Exact pyspades movement speeds and weapon cooldowns for the forensics thresholds.
