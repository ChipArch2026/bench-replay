#!/usr/bin/env python3
"""Exercise the acquisition and replay CLI against a local SCPI software emulator."""
import argparse
from contextlib import ExitStack
import json
from math import exp
from pathlib import Path
import shutil
from socketserver import StreamRequestHandler, TCPServer
import struct
import subprocess
import sys
from threading import Thread

ROOT = Path(__file__).resolve().parent
DT = 0.1e-6
CURRENT = []
VOLTAGE = []
voltage = 1.2 - 0.26 * 0.01
for index in range(1001):
    high = min(1, max(0, (index-100)/5)) - min(1, max(0, (index-510)/5))
    charge = round((.01+.09*high) * 10000)
    if CURRENT:
        tau = .26*10e-6
        target = 1.2-.26*charge/10000
        slope = -.26*(charge-CURRENT[-1])/10000/DT
        voltage = target-slope*tau + (voltage - (1.2-.26*CURRENT[-1]/10000) + slope*tau)*exp(-DT/tau)
    CURRENT.append(charge)
    VOLTAGE.append(voltage)


def block(payload):
    size = str(len(payload)).encode("ascii")
    return b"#" + str(len(size)).encode("ascii") + size + payload + b"\n"


def handler(role, state):
    class Device(StreamRequestHandler):
        def handle(self):
            for line in self.rfile:
                command = line.decode("ascii").strip()
                state["commands"].append((role,command))
                response = None
                if command == "*IDN?":
                    response = f"ChipStudio Emulator,{role},virtual,1.0\n".encode("ascii")
                elif role == "load":
                    if command == ":LOAD:STEP":
                        if not state["armed"]:
                            raise RuntimeError("Load step arrived before arming the scope")
                        state.update(triggered=True,output=True)
                    elif command == ":OUTPUT OFF":
                        state["output"] = False
                    elif command == ":OUTPUT?":
                        response = b"1\n" if state["output"] else b"0\n"
                    elif command == ":LOAD:PROGRAM?":
                        response = b"0.010 A -> 0.100 A -> 0.010 A\n"
                else:
                    if command == ":SINGLE":
                        state["armed"] = True
                    elif command == ":STATE?":
                        response = b"STOP\n" if state["triggered"] else b"WAIT\n" if state["armed"] else b"RUN\n"
                    elif command == ":WAVE:CURRENT?":
                        response = block(struct.pack(f"<{len(CURRENT)}h",*CURRENT))
                    elif command == ":WAVE:VOLTAGE?":
                        response = block(",".join(f"{v:.15g}" for v in VOLTAGE).encode("ascii"))
                    elif command == ":TIME:INCREMENT?":
                        response = b"1e-7\n"
                    elif command == ":TRIGGER:LEVEL?":
                        response = b"0.055\n"
                if response is not None:
                    self.wfile.write(response)
    return Device


def serve(stack, role, state):
    server = stack.enter_context(TCPServer(("127.0.0.1",0),handler(role,state)))
    thread = Thread(target=server.serve_forever,daemon=True)
    thread.start()
    stack.callback(server.shutdown)
    return f"tcp://127.0.0.1:{server.server_address[1]}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    parser.add_argument("--spectre",default="spectre")
    args = parser.parse_args()
    destination = args.output.resolve()
    destination.mkdir(parents=True)
    spectre = shutil.which(args.spectre)
    if not spectre:
        parser.error("Spectre executable not found")
    state = {"commands":[], "armed":False, "triggered":False, "output":False}
    with ExitStack() as stack:
        profile = json.loads((ROOT / "examples" / "emulator-profile.json").read_text())
        for role in ("scope","load"):
            profile[role]["address"] = serve(stack,role,state)
        settings = destination / "profile.json"
        settings.write_text(json.dumps(profile,indent=2)+"\n",encoding="utf-8")
        subprocess.run([sys.executable,str(ROOT / "bench_replay.py"),"capture",str(settings),
                        str(destination / "capture")],check=True)
    assert state["armed"] and state["triggered"] and not state["output"]
    (destination / "emulator-commands.json").write_text(json.dumps(state["commands"],indent=2)+"\n",encoding="utf-8")
    result = destination / "replay"
    subprocess.run([sys.executable,str(ROOT / "bench_replay.py"),"replay",str(destination / "capture"),
                    str(ROOT / "examples" / "rc-output.scs"),str(result),"--trigger-a","0.055",
                    "--band-v","0.002","--dwell-s","4e-6","--spectre",spectre],check=True)
    verify = json.loads((result / "verification.json").read_text())
    assert verify["origin"] == "instrument_emulator" and verify["samples"] == 1001
    assert .001 < verify["peak_abs_error_v"] < .003
    assert verify["reference"]["recovered_s"] is not None and verify["spectre"]["recovered_s"] is not None
    data = [float(line.split()[1]) for line in (result / "load.pwl").read_text().splitlines()]
    assert data == [v*.0001 for v in CURRENT]
    print("SCPI emulator capture, cleanup, exact PWL samples and Spectre replay verified")


if __name__ == "__main__":
    main()
