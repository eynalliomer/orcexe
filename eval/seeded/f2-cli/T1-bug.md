Position 0 is accepted: the range check misses the lower bound, so `remove 0` runs `del notes[-1]` and silently deletes the last note.
