import random, sys
print(random.randint(1, int(sys.argv[1]) if len(sys.argv) > 1 else 6))
