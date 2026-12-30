"""The CRF search on simulated score curves, compared with trying every value."""
import os, random, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import job, media as M
random.seed(1); R = job.Rules(); bad = rounds = most = given_up = lost = 0; N = 20000
for _ in range(N):
    top, slope, bend, spread, q0, q = random.uniform(62, 98), random.uniform(.3, 2.5), random.uniform(0, .04), random.uniform(0, 9), random.uniform(.2, 1.6), random.uniform(.05, .11); jit = {c: random.gauss(0, .15) for c in range(60)}
    def trial(c):
        n[0] += 1; a = top - slope * (c - 18) - bend * (c - 18) ** 2 + jit[c]
        return dict(avg=a, low=a - spread, ratio=q0 * 2.718 ** (-q * (c - 18)))
    n = [0]; good = [c for c in range(R.crf_min, R.crf_max + 1) if (r := trial(c))["avg"] >= R.score and r["low"] >= R.score_min and r["ratio"] <= .7]; n[0] = 0
    try: c, r = job.find_crf(trial, R)
    except M.Skip: c = None
    rounds += n[0]; most = max(most, n[0])
    if c is None: given_up += bool(good) and max(good) > 18 and trial(max(good))["avg"] > R.score + .7; continue
    if c not in good: bad += 1
    elif max(good) - c > 0: lost += trial(c)["ratio"] / trial(max(good))["ratio"] - 1
# the scenes of the final check get their say before the whole video is encoded
whole = smaller = wrong = 0
for _ in range(N):
    top, slope, spread, q0, q, harder = random.uniform(73, 97), random.uniform(.5, 1.6), random.uniform(0, 6), random.uniform(.1, .5), random.uniform(.05, .11), random.gauss(1, 2); tried = []
    def one(c): a = top - slope * (c - 18); return dict(avg=a, low=a - spread, ratio=q0 * 2.718 ** (-q * (c - 18)))
    def two(c): tried.append(c); a = one(c)["avg"] - harder; return dict(avg=a, low=a - spread, ratio=1.2 * q0 * 2.718 ** (-q * (c - 18)))
    fits = lambda c: all(r["avg"] >= R.score and r["low"] >= R.score_min for r in (one(c), two(c)))
    try: c, r = job.find_both(one, two, R)
    except M.Skip: continue
    assert c in tried, "the scenes of the final check were not tried"
    assert abs(r["ratio"] - (one(c)["ratio"] + two(c)["ratio"]) / 2) < 1e-9, "the size is not that of both sets"
    assert job.find_both(one, [], R) == job.find_crf(one, R)
    whole += 1; wrong += not fits(c); smaller += c < R.crf_max and fits(c + 1)
print(f"both sets of scenes: {whole} videos, {wrong} would score too low in the end, {smaller / whole:.1%} could be a little smaller"); assert whole > N / 2 and not wrong and smaller < whole * .3
# a whole encode that was not good enough: the second time it is known how much a step brings
for missed, want in (([(30, -2.02)], 28), ([(30, -2.02), (28, -.9)], 25), ([(26, -1.14)], 24), ([(26, -4), (24, -.5)], 23), ([(30, -2), (29, -2.1)], 21), ([(20, -9)], 18), ([(19, -.01)], 18)): assert job.next_crf(missed, R) == want, (missed, job.next_crf(missed, R))
tries = {1: 0, 2: 0, 3: 0}
for _ in range(N):
    slope, bend, start, crf, missed = random.uniform(.4, 1.6), random.uniform(0, .04), random.uniform(-4.5, -.01), 30, []
    for k in (1, 2, 3):
        x = 30 - crf; m = start + slope * x + bend * x * (24 - x) / 2 * .2 + random.gauss(0, .05)
        if m >= 0: break
        missed.append((crf, m)); crf = job.next_crf(missed, R)
    tries[k] += m >= 0
print(f"after a whole encode that scored too low: {tries}, {1 - sum(tries.values()) / N:.2%} never good enough"); assert sum(tries.values()) > N * .99
# sound is only moved if every packet is played equally late after its decode time
run = M.run; at = lambda lag, n=200: [(k * .0232 + lag(k), k * .0232) for k in range(n)]
for what, x, want in (("all", at(lambda k: .08), .08), ("none", at(lambda k: 0), 0), ("only the first", at(lambda k: .0232 * (k == 0)), 0), ("until the middle", at(lambda k: .04 * (k < 100)), 0), ("all but the last", at(lambda k: .04 * (k < 199)), 0),
                      ("others without a time", at(lambda k: .04, 1) + [("N/A", "N/A")] * 9, 0), ("others without a decode time", at(lambda k: .04, 1) + [(k * .0232, "N/A") for k in range(9)], 0), ("one packet", at(lambda k: .04, 1), 0), ("nothing", [], 0)):
    M.run = lambda *_: type("R", (), {"stdout": "".join(",".join(q if isinstance(q, str) else f"{q:.6f}" for q in p) + "\n" for p in x)}); got = job.sound_lag("x", 0)
    assert abs(got[1] - want) < 1e-5 and abs(got[0] - want) < 1e-5, (what, got)
M.run = run; print("sound is only moved as a whole")
# names stay out of the log, however a tool or Python writes them
for name in ("plain name", "Umläut {n} 100%", "na\udcefve \udce4", "it's \"q\"", "tab\there"):
    p = f"/lib/some dir ü/{name}.avi"; raw = os.fsencode(p)
    for text in (p, raw.decode(errors="replace"), repr(p), ascii(p), str(FileNotFoundError(2, "gone", p)), p[:-4] + ".mp4", p[:-4] + " (2).mp4"):
        out = job.scrub("x " + text + " y", p); assert name not in out and "some dir" not in out and name[-4:] not in out, (name, out)
print("names stay out of the log")
print(f"{N} curves: {bad} wrong answers, {given_up} wrongly given up, {rounds / N:.1f} rounds on average, {most} at most, {lost / N:.1%} larger than the best choice"); sys.exit(bool(bad or given_up > N * .005))
