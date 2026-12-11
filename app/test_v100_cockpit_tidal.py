"""Numerical checks for the cockpit's finite tidal motion."""

import json
import math
from pathlib import Path
import re
import shutil
import unittest

from core import proc


ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / "scripts/cockpit_assets/cockpit_stage.js"
NODE = shutil.which("node")
DT = 1 / 60
COUNT = 500

NODE_PROBE = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const stage = fs.readFileSync(process.argv[1], 'utf8');
const source = stage.slice(stage.indexOf('const MOTION'), stage.indexOf('const stageEl'));
const {MOTION, breathPhase, tidalOffset, settleFactors, springStep} = vm.runInNewContext(
  source + '\n({MOTION, breathPhase, tidalOffset, settleFactors, springStep})'
);
const {dt, particles, samples} = input;
const pull = settleFactors(dt, false);
const springBack = settleFactors(dt, true);
const idle = Object.freeze({value: 0, speed: 0});
const states = particles.map(() => idle);
let att = 0;
for (let frame = 0; frame < 270; frame++) {
  att += (1 - att) * MOTION.engageBlend;
  for (const [i, [slot, mobility]] of particles.entries()) {
    states[i] = springStep(states[i], tidalOffset(slot, mobility, att, 0), dt, pull, MOTION.angularSpeedLimit);
  }
}
assert.deepEqual(idle, {value: 0, speed: 0});
const held = states.slice();
const switched = states.map((state, i) => {
  const [slot, mobility] = particles[i];
  return springStep(state, tidalOffset(slot, mobility, att, Math.PI), dt, pull, MOTION.angularSpeedLimit);
});
const overshoot = states.map(() => 0);
for (let frame = 0; frame < 132; frame++) {
  for (let i = 0; i < states.length; i++) {
    states[i] = springStep(states[i], 0, dt, springBack, MOTION.angularSpeedLimit);
    overshoot[i] = Math.max(overshoot[i], -states[i].value * Math.sign(held[i].value));
  }
}
let parked = {value: 450, speed: 0};
let parkingOvershoot = 0;
for (let frame = 0; frame < 132; frame++) {
  parked = springStep(parked, 0, dt, springBack, MOTION.parkingSpeedLimit);
  parkingOvershoot = Math.max(parkingOvershoot, -parked.value);
}
console.log(JSON.stringify({
  held, switched, returned: states, overshoot, parked, parkingOvershoot,
  breath: samples.map(args => breathPhase(...args)),
}));
"""


def mirror_probe(motion, particles, samples):
    """Run the same probe from MOTION when a Node executable is unavailable."""
    def factors(returning):
        frequency = motion["returnFrequency" if returning else "pullFrequency"]
        decay = frequency * (motion["returnDamping"] if returning else 1)
        oscillation = math.sqrt(frequency ** 2 - decay ** 2)
        envelope = math.exp(-decay * DT)
        cosine = envelope * math.cos(oscillation * DT)
        sine = envelope * (math.sin(oscillation * DT) / oscillation if returning else DT)
        return decay, frequency ** 2, cosine, sine

    def step(state, goal, coefficients, speed_limit):
        decay, stiffness, cosine, sine = coefficients
        error = state["value"] - goal
        speed = state["speed"]
        delta = goal + cosine * error + sine * (speed + decay * error) - state["value"]
        velocity = cosine * speed - sine * (decay * speed + stiffness * error)
        max_step = speed_limit * DT
        return {
            "value": state["value"] + max(-max_step, min(max_step, delta)),
            "speed": max(-speed_limit, min(speed_limit, velocity)),
        }

    def breath(time, layer, reduced):
        effective_time = time * (motion["reducedSpeed"] if reduced else 1)
        amplitude = motion["breathAmplitude"][layer] * (motion["reducedAmplitude"] if reduced else 1)
        phase = effective_time / motion["breathSeconds"] - motion["breathLag"][layer]
        return 1 + amplitude * math.sin(math.tau * phase)

    def pull_toward(state, i, direction):
        slot, mobility = particles[i]
        goal = att * mobility * motion["tidalPull"] * math.sin(direction - slot)
        return step(state, goal, pull, motion["angularSpeedLimit"])

    pull, recoil = factors(False), factors(True)
    states = [{"value": 0, "speed": 0} for _ in particles]
    att = 0
    for _ in range(270):
        att += (1 - att) * motion["engageBlend"]
        states = [pull_toward(state, i, 0) for i, state in enumerate(states)]
    held = states
    switched = [pull_toward(state, i, math.pi) for i, state in enumerate(held)]
    overshoot = [0] * len(held)
    parked = {"value": 450, "speed": 0}
    parking_overshoot = 0
    for _ in range(132):
        states = [step(state, 0, recoil, motion["angularSpeedLimit"]) for state in states]
        for i, state in enumerate(states):
            overshoot[i] = max(overshoot[i], -state["value"] * math.copysign(1, held[i]["value"]))
        parked = step(parked, 0, recoil, motion["parkingSpeedLimit"])
        parking_overshoot = max(parking_overshoot, -parked["value"])
    return {
        "held": held, "switched": switched, "returned": states, "overshoot": overshoot,
        "parked": parked, "parkingOvershoot": parking_overshoot,
        "breath": [breath(*args) for args in samples],
    }


class CockpitTidalTests(unittest.TestCase):
    def setUp(self):
        source = STAGE.read_text(encoding="utf-8")
        self.motion = json.loads(re.search(r"const MOTION = ([{].*?\n[}]);", source, re.S)[1])
        lowest = self.motion["mobilityMin"]
        self.particles = [
            (math.tau * (i + 0.5) / COUNT, lowest + (1 - lowest) * ((i * 157) % COUNT) / (COUNT - 1))
            for i in range(COUNT)
        ]
        self.layers = {"glow": 0.15, "edges": 0.08, "ring": 0.035, "dust": 0.10}
        self.samples = []
        for reduced in (False, True):
            period = self.motion["breathSeconds"] / (self.motion["reducedSpeed"] if reduced else 1)
            for layer in self.layers:
                peak = (self.motion["breathLag"][layer] + 0.25) * period
                self.samples.extend((time, layer, reduced) for time in (
                    peak, peak + period / 2, peak + period, peak + period / 4,
                ))

    def check_probe(self, model):
        held, switched, returned = (model[key] for key in ("held", "switched", "returned"))
        self.assertEqual((len(held), len(switched), len(returned)), (COUNT, COUNT, COUNT))
        self.assertLess(max(abs(state["speed"]) for state in held), 0.001)
        self.assertLessEqual(max(abs(state["value"]) for state in held), self.motion["tidalPull"])
        self.assertLessEqual(
            max(abs(a["value"] - b["value"]) for a, b in zip(held, switched)),
            self.motion["angularSpeedLimit"] * DT + 1e-9,
        )
        front = sum(math.cos(slot + state["value"]) > 0 for (slot, _), state in zip(self.particles, held))
        uniform = COUNT / 2
        self.assertGreater(front, uniform * 1.40)
        self.assertLess(COUNT - front, uniform * 0.60)
        self.assertGreater(sum(m >= self.motion["haloThreshold"] for _, m in self.particles) / COUNT, 0.35)
        self.assertLess(sum(m >= self.motion["haloThreshold"] for _, m in self.particles) / COUNT, 0.45)
        restored_front = sum(
            math.cos(slot + state["value"]) > 0 for (slot, _), state in zip(self.particles, returned)
        )
        self.assertLess(abs(restored_front - uniform) / uniform, 0.02)
        for start, end, overshoot in zip(held, returned, model["overshoot"]):
            self.assertLess(abs(end["value"]), 0.02 * abs(start["value"]))
            self.assertLessEqual(overshoot, 0.08 * abs(start["value"]))
        self.assertLess(abs(model["parked"]["value"]), 450 * 0.02)
        self.assertLessEqual(model["parkingOvershoot"], 450 * 0.08)

        self.assertGreaterEqual(self.motion["breathSeconds"], 5.5)
        self.assertLessEqual(self.motion["breathSeconds"], 6)
        self.assertGreater(self.motion["reducedSpeed"], 0)
        self.assertLess(self.motion["reducedSpeed"], 1)
        lags = tuple(self.motion["breathLag"][layer] for layer in self.layers)
        for first, second in zip(lags, lags[1:]):
            self.assertGreaterEqual(second - first, 0.15 - 1e-9)
            self.assertLessEqual(second - first, 0.35)
        readings = iter(model["breath"])
        for scale in (1, 0.5):
            for amplitude in self.layers.values():
                self.assertAlmostEqual(next(readings), 1 + amplitude * scale)
                self.assertAlmostEqual(next(readings), 1 - amplitude * scale)
                self.assertAlmostEqual(next(readings), 1 + amplitude * scale)
                self.assertAlmostEqual(next(readings), 1)

    def test_stage_numerics_in_node(self):
        if NODE is None:
            self.skipTest("Node.js unavailable; the Python mirror exercises the same formulae")
        result = proc.run(
            [NODE, "-e", NODE_PROBE, str(STAGE)], cwd=ROOT, encoding="utf-8",
            input=json.dumps({"particles": self.particles, "samples": self.samples, "dt": DT}),
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_probe(json.loads(result.stdout))

    def test_python_mirror(self):
        self.check_probe(mirror_probe(self.motion, self.particles, self.samples))
