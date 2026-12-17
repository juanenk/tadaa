"""CLI entry points for tadaa: scan, sniff, relay, and probe."""

from __future__ import annotations

import argparse
import sys
import threading
import time


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

def scan(argv: list[str] | None = None) -> None:
    """Frequency sweep entry point (tadaa-scan)."""
    parser = argparse.ArgumentParser(
        prog="tadaa-scan",
        description="Sweep a range of frequencies and display RSSI at each step.",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=863_000_000,
        metavar="HZ",
        help="Start frequency in Hz (default: 863000000)",
    )
    parser.add_argument(
        "--end",
        type=int,
        default=870_000_000,
        metavar="HZ",
        help="End frequency in Hz (default: 870000000)",
    )
    parser.add_argument(
        "--step",
        type=int,
        default=100_000,
        metavar="HZ",
        help="Step size in Hz (default: 100000)",
    )
    parser.add_argument(
        "--dwell",
        type=float,
        default=0.005,
        metavar="S",
        help="Dwell time per frequency in seconds (default: 0.005)",
    )
    parser.add_argument(
        "--spi-bus",
        type=int,
        default=0,
        metavar="N",
        help="SPI bus number (default: 0)",
    )
    parser.add_argument(
        "--spi-cs",
        type=int,
        default=0,
        metavar="N",
        help="SPI chip-select number (default: 0)",
    )

    args = parser.parse_args(argv)

    from tadaa.cc1101.driver import CC1101Driver
    from tadaa.sniffer.scanner import FrequencyScanner

    with CC1101Driver(bus=args.spi_bus, device=args.spi_cs) as driver:
        scanner = FrequencyScanner(driver)
        print(f"{'Frequency (MHz)':>18}  {'RSSI (dBm)':>10}  Signal")
        print("-" * 50)
        results = scanner.scan(
            start_hz=args.start,
            end_hz=args.end,
            step_hz=args.step,
            dwell_s=args.dwell,
        )
        for r in results:
            bar_len = max(0, min(30, int((r.rssi_dbm + 110) * 30 / 60)))
            bar = "#" * bar_len
            print(f"{r.frequency_hz / 1e6:>18.3f}  {r.rssi_dbm:>10.1f}  {bar}")

        if results:
            peak = FrequencyScanner.find_peak(results)
            print()
            print(
                f"Peak: {peak.frequency_hz / 1e6:.3f} MHz  "
                f"RSSI={peak.rssi_dbm:.1f} dBm"
            )


# ---------------------------------------------------------------------------
# sniff
# ---------------------------------------------------------------------------

def sniff(argv: list[str] | None = None) -> None:
    """Packet capture entry point (tadaa-sniff)."""
    parser = argparse.ArgumentParser(
        prog="tadaa-sniff",
        description="Capture IEEE 802.15.4 packets on the specified frequency.",
    )
    parser.add_argument(
        "-f", "--frequency",
        type=int,
        required=True,
        metavar="HZ",
        help="Carrier frequency in Hz (e.g. 868300000)",
    )
    parser.add_argument(
        "-d", "--duration",
        type=float,
        default=60.0,
        metavar="S",
        help="Capture duration in seconds (default: 60)",
    )
    parser.add_argument(
        "-o", "--output",
        type=str,
        default=None,
        metavar="FILE",
        help="Write captured packets to FILE as JSON lines",
    )
    parser.add_argument(
        "-c", "--config",
        type=str,
        default=None,
        metavar="NAME",
        help="Radio config preset name (see SCAN_CONFIGS; default: tado_primary_gfsk_38k4)",
    )
    parser.add_argument(
        "--spi-bus",
        type=int,
        default=0,
        metavar="N",
        help="SPI bus number (default: 0)",
    )
    parser.add_argument(
        "--spi-cs",
        type=int,
        default=0,
        metavar="N",
        help="SPI chip-select number (default: 0)",
    )

    args = parser.parse_args(argv)

    from pathlib import Path
    from tadaa.cc1101.driver import CC1101Driver
    from tadaa.cc1101.config import SCAN_CONFIGS, RadioConfig
    from tadaa.sniffer.capture import PacketCapture
    from tadaa.sniffer.analyzer import TrafficAnalyzer

    radio_cfg: RadioConfig | None = None
    if args.config is not None:
        for cfg in SCAN_CONFIGS:
            if cfg.name == args.config:
                radio_cfg = cfg
                break
        if radio_cfg is None:
            print(
                f"Unknown config preset '{args.config}'. "
                f"Available: {[c.name for c in SCAN_CONFIGS]}",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        base = SCAN_CONFIGS[0]
        radio_cfg = RadioConfig(
            name=base.name,
            frequency_hz=args.frequency,
            data_rate_baud=base.data_rate_baud,
            modulation=base.modulation,
            deviation_hz=base.deviation_hz,
            sync_word=base.sync_word,
            bandwidth_khz=base.bandwidth_khz,
        )

    log_path = Path(args.output) if args.output else None

    print(
        f"Sniffing {args.frequency / 1e6:.3f} MHz "
        f"for {args.duration:.0f}s ..."
    )

    with CC1101Driver(bus=args.spi_bus, device=args.spi_cs) as driver:
        capture = PacketCapture(driver, radio_cfg)
        packets = capture.run(duration_s=args.duration, log_path=log_path)

    print(f"Captured {len(packets)} packet(s).")

    if packets:
        analyzer = TrafficAnalyzer(packets)
        report = analyzer.analyze()
        print(report.summary())

    if args.output:
        print(f"Log written to {args.output}")


# ---------------------------------------------------------------------------
# relay
# ---------------------------------------------------------------------------

def relay(argv: list[str] | None = None) -> None:
    """Relay daemon entry point (tadaa-relay)."""
    parser = argparse.ArgumentParser(
        prog="tadaa-relay",
        description="Receive, deduplicate, and retransmit 868 MHz packets.",
    )
    parser.add_argument(
        "-f", "--frequency",
        type=int,
        default=None,
        metavar="HZ",
        help="Carrier frequency in Hz (default: the preset's, 868375000)",
    )
    parser.add_argument(
        "-c", "--config",
        type=str,
        default=None,
        metavar="NAME",
        help="Radio config preset name (default: tado_gfsk_50k)",
    )
    parser.add_argument(
        "--stats-port",
        type=int,
        default=8080,
        metavar="PORT",
        help="TCP port for the HTTP stats server (default: 8080)",
    )
    parser.add_argument(
        "--stats-host",
        type=str,
        default="127.0.0.1",
        metavar="ADDR",
        help="Address for the stats server (default: 127.0.0.1; 0.0.0.0 = whole LAN)",
    )
    parser.add_argument(
        "--settings",
        type=str,
        default=None,
        metavar="FILE",
        help="JSON file where run-time settings are kept (e.g. /var/lib/tadaa/settings.json)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log every packet")
    parser.add_argument(
        "--spi-bus",
        type=int,
        default=0,
        metavar="N",
        help="SPI bus number (default: 0)",
    )
    parser.add_argument(
        "--spi-cs",
        type=int,
        default=0,
        metavar="N",
        help="SPI chip-select number (default: 0)",
    )

    args = parser.parse_args(argv)

    import asyncio
    import logging
    import signal
    from tadaa.cc1101.driver import CC1101Driver
    from tadaa.cc1101.config import SCAN_CONFIGS, RadioConfig
    from tadaa.relay.daemon import RelayDaemon
    from tadaa.relay.settings import RelaySettings
    from tadaa.relay.stats import create_stats_app
    from aiohttp import web

    # journald already timestamps every line.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    radio_cfg: RadioConfig | None = None
    if args.config is not None:
        for cfg in SCAN_CONFIGS:
            if cfg.name == args.config:
                radio_cfg = cfg
                break
        if radio_cfg is None:
            print(
                f"Unknown config preset '{args.config}'. "
                f"Available: {[c.name for c in SCAN_CONFIGS]}",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        base = SCAN_CONFIGS[0]
        freq = args.frequency
        if freq == 868_300_000:
            # Old service files pass the upstream value, which hears no Tado traffic.
            logging.getLogger("tadaa").warning("Ignoring -f 868300000 (old default); using %d Hz", base.frequency_hz)
            freq = None
        radio_cfg = RadioConfig(
            name=base.name,
            frequency_hz=freq or base.frequency_hz,
            data_rate_baud=base.data_rate_baud,
            modulation=base.modulation,
            deviation_hz=base.deviation_hz,
            sync_word=base.sync_word,
            bandwidth_khz=base.bandwidth_khz,
            sync_mode=base.sync_mode,
        )

    settings = RelaySettings.load(args.settings)

    with CC1101Driver(bus=args.spi_bus, device=args.spi_cs) as driver:
        daemon = RelayDaemon(driver=driver, config=radio_cfg, settings=settings)

        def _stop(signum, _frame) -> None:
            logging.getLogger("tadaa").info("Signal %d received, stopping", signum)
            daemon.stop()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        app = create_stats_app(daemon.stats, settings)

        def _run_stats_server() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            runner = web.AppRunner(app, access_log=None)
            loop.run_until_complete(runner.setup())
            site = web.TCPSite(runner, args.stats_host, args.stats_port)
            loop.run_until_complete(site.start())
            loop.run_forever()

        stats_thread = threading.Thread(
            target=_run_stats_server,
            daemon=True,
            name="stats-server",
        )
        stats_thread.start()

        print(
            f"Relay daemon starting at {radio_cfg.frequency_hz / 1e6:.3f} MHz "
            f"(stats on {args.stats_host}:{args.stats_port})",
            flush=True,
        )
        try:
            daemon.run()
        except RuntimeError as exc:
            print(f"tadaa-relay: {exc}", file=sys.stderr)
            sys.exit(1)


# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------

def probe(argv: list[str] | None = None) -> None:
    """Radio config probe entry point (tadaa-probe)."""
    parser = argparse.ArgumentParser(
        prog="tadaa-probe",
        description="Try many sync words and data rates to find the correct radio config.",
    )
    parser.add_argument(
        "-f", "--frequency",
        type=int,
        default=868_300_000,
        metavar="HZ",
        help="Carrier frequency in Hz (default: 868300000)",
    )
    parser.add_argument(
        "-d", "--duration",
        type=float,
        default=5.0,
        metavar="S",
        help="Dwell time per configuration in seconds (default: 5)",
    )
    parser.add_argument(
        "-o", "--output",
        type=str,
        default=None,
        metavar="FILE",
        help="Write results to FILE as JSON",
    )
    parser.add_argument(
        "--spi-bus",
        type=int,
        default=0,
        metavar="N",
        help="SPI bus number (default: 0)",
    )
    parser.add_argument(
        "--spi-cs",
        type=int,
        default=0,
        metavar="N",
        help="SPI chip-select number (default: 0)",
    )

    args = parser.parse_args(argv)

    import json
    from pathlib import Path
    from tadaa.cc1101.driver import CC1101Driver
    from tadaa.sniffer.probe import probe as run_probe

    print(
        f"Probing {args.frequency / 1e6:.3f} MHz -- "
        f"{args.duration:.0f}s per config, ~{13 * 6 * 2 * args.duration / 60:.0f} min total"
    )
    print("Trigger Tado activity (change a temperature) during this scan!")
    print()

    with CC1101Driver(bus=args.spi_bus, device=args.spi_cs) as driver:
        results = run_probe(
            driver,
            frequency_hz=args.frequency,
            duration_per_config_s=args.duration,
        )

    valid = [r for r in results if r["valid_802154"] > 0]
    print()
    if valid:
        print(f"=== FOUND {len(valid)} config(s) with valid 802.15.4 frames ===")
        for v in valid:
            print(
                f"  sync={v['sync_word']} ({v['sync_name']}) "
                f"rate={v['data_rate']} {v['modulation']} "
                f"=> {v['valid_802154']} valid frames"
            )
            for f in v["frames"][:3]:
                print(f"    {f['parsed']['frame_type']} seq={f['parsed']['seq_num']} "
                      f"RSSI={f['rssi_dbm']:.1f} len={f['length']} {f['hex'][:60]}")
    else:
        print("No valid 802.15.4 frames found with any configuration.")
        print("Try: different frequency, longer dwell time, or ensure Tado is active.")

    if args.output:
        with open(args.output, "w") as fh:
            json.dump(results, fh, indent=2)
        print(f"\nFull results written to {args.output}")


# ---------------------------------------------------------------------------
# escucha
# ---------------------------------------------------------------------------

def escucha(argv: list[str] | None = None) -> None:
    """Radio energy listener (tadaa-escucha). The relay must be stopped."""
    parser = argparse.ArgumentParser(
        prog="tadaa-escucha",
        description="Listen for radio bursts on 868.3 MHz and sweep 863-870 MHz (max hold), "
                    "independent of sync word and data rate.",
    )
    parser.add_argument("--minutos", type=float, default=10.0, help="Total time (default 10): half watching, half sweeping")
    parser.add_argument("-f", "--frequency", type=int, default=868_300_000, metavar="HZ")
    parser.add_argument("-o", "--output", default="/var/lib/tadaa/escucha.json", metavar="FILE")
    parser.add_argument("--probar", action="store_true",
                        help="Instead of listening for energy, try frequency/rate/sync combinations around "
                             "868.4 MHz and count frames with a valid checksum")
    parser.add_argument("--segundos", type=float, default=15.0, help="Seconds per combination with --probar")
    parser.add_argument("--afinar", action="store_true",
                        help="Fine-tune deviation and bandwidth of the Tado config (about 6 minutes)")
    args = parser.parse_args(argv)

    if args.afinar:
        import json
        from pathlib import Path
        from tadaa.cc1101.config import SCAN_CONFIGS
        from tadaa.cc1101.driver import CC1101Driver
        from tadaa.sniffer import escucha as esc
        base = SCAN_CONFIGS[0]
        devs = [19_000, 25_000, 32_000, 40_000]
        bws = [162.0, 203.0, 270.0, 325.0]
        started = time.time()
        print(f"Afinando {base.name} ({len(devs) * len(bws)} combinaciones, 6 vueltas de 3,5 s)", flush=True)
        with CC1101Driver() as driver:
            res = esc.afinar(driver, base, devs, bws, rounds=6, seconds_each=3.5)
        ranked = sorted((r for r in res if r["strong"] >= 20), key=lambda r: (r["pct"], r["valid"]), reverse=True)
        print("Mejores:")
        for r in ranked[:5]:
            print(f"  desviacion {r['dev']} Hz, ancho {r['bw']} kHz: {r['pct']} % ({r['valid']}/{r['strong']})")
        prev = {}
        try:
            prev = json.loads(Path(args.output).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        prev["afinar"] = {"time": int(started), "base": base.name, "results": res}
        Path(args.output).write_text(json.dumps(prev), encoding="utf-8")
        print(f"Resultado guardado en {args.output}")
        return

    if args.probar:
        import json
        from pathlib import Path
        from tadaa.cc1101.driver import CC1101Driver
        from tadaa.sniffer import escucha as esc
        freqs = [868_350_000, 868_400_000, 868_450_000, 868_300_000]
        rates = [(38_400, 20_000), (50_000, 25_000), (9_600, 5_000)]
        syncs = [0x91D3, 0xD391]
        started = time.time()
        with CC1101Driver() as driver:
            res = esc.probar(driver, freqs, rates, syncs, args.segundos)
        best = sorted(res, key=lambda r: (r["valid"], r["pkts"]), reverse=True)[:5]
        print("Mejores:")
        for r in best:
            print(f"  {r['mhz']} MHz {r['baud']} bd sync {r['sync']}: {r['valid']} validos de {r['pkts']}")
        prev = {}
        try:
            prev = json.loads(Path(args.output).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        prev["probar"] = {"time": int(started), "seconds_each": args.segundos, "results": res}
        Path(args.output).write_text(json.dumps(prev), encoding="utf-8")
        print(f"Resultado guardado en {args.output}")
        return

    import json
    from pathlib import Path
    from tadaa.cc1101.driver import CC1101Driver
    from tadaa.sniffer import escucha as esc

    half = args.minutos * 60 / 2
    started = time.time()
    with CC1101Driver() as driver:
        print(f"Escuchando {args.frequency / 1e6:.3f} MHz durante {half / 60:.1f} min...", flush=True)
        w = esc.watch(driver, args.frequency, half)
        print(f"  ruido {w['floor']} dBm, {len(w['bursts'])} rafagas por encima de {w['threshold']} dBm", flush=True)
        print(f"Barriendo 863-870 MHz durante {half / 60:.1f} min...", flush=True)
        sweeps, h = esc.hold(driver, 863_000_000, 870_000_000, 100_000, half)
    top = sorted(h, key=lambda r: r["peak"], reverse=True)[:8]
    for r in top:
        print(f"  {r['mhz']:.3f} MHz  pico {r['peak']} dBm  ruido {r['floor']} dBm  veces {r['hits']}")
    result = {"time": int(started), "minutes": args.minutos, "watch": dict(w, bursts=w["bursts"][:300]),
              "bursts_total": len(w["bursts"]), "sweeps": sweeps, "hold": h}
    Path(args.output).write_text(json.dumps(result), encoding="utf-8")
    print(f"Resultado guardado en {args.output}")
