"""The CRF search on simulated score curves, compared with trying every value."""
import os, random, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import job, media as M
random.seed(1); R = job.Rules(); bad = rounds = most = given_up = lost = 0; N = 20000
for _ in range(N):
    top, slope, bend, spread, q0, q = random.uniform(55, 95), random.uniform(.3, 2.5), random.uniform(0, .04), random.uniform(0, 9), random.uniform(.2, 1.6), random.uniform(.05, .11); jit = {c: random.gauss(0, .15) for c in range(60)}
    def trial(c):
        n[0] += 1; a = top - slope * (c - 18) - bend * (c - 18) ** 2 + jit[c]
        return dict(avg=a, low=a - spread, ratio=q0 * 2.718 ** (-q * (c - 18)))
    n = [0]; good = [c for c in range(18, 37) if (r := trial(c))["avg"] >= 65 and r["low"] >= 60 and r["ratio"] <= .7]; n[0] = 0
    try: c, r = job.find_crf(trial, R)
    except M.Skip: c = None
    rounds += n[0]; most = max(most, n[0])
    if c is None: given_up += bool(good) and max(good) > 18 and trial(max(good))["avg"] > 65.7; continue
    if c not in good: bad += 1
    elif max(good) - c > 0: lost += trial(c)["ratio"] / trial(max(good))["ratio"] - 1
# names stay out of the log, however a tool or Python writes them
for name in ("plain name", "Umläut {n} 100%", "na\udcefve \udce4", "it's \"q\"", "tab\there"):
    p = f"/lib/some dir ü/{name}.avi"; raw = os.fsencode(p)
    for text in (p, raw.decode(errors="replace"), repr(p), ascii(p), str(FileNotFoundError(2, "gone", p)), p[:-4] + ".mp4", p[:-4] + " (2).mp4"):
        out = job.scrub("x " + text + " y", p); assert name not in out and "some dir" not in out and name[-4:] not in out, (name, out)
print("names stay out of the log")
print(f"{N} curves: {bad} wrong answers, {given_up} wrongly given up, {rounds / N:.1f} rounds on average, {most} at most, {lost / N:.1%} larger than the best choice"); sys.exit(bool(bad or given_up > N * .005))
