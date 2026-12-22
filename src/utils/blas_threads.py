"""Run numpy's matrix maths on one thread, so it cannot freeze the window.

numpy's maths library (OpenBLAS) starts a pool of threads the first time it
multiplies matrices, and has fork() shut that pool down first, every time
anything in the program starts a process that way.  If the two meet, the
shutdown can wait for a thread that never ends, and whoever called fork()
waits with it.

On Linux the desktop's file window does call fork(), from inside Snipwright:
GTK loads its icons through glycin, which starts a helper for them.  So
opening Import Project in the second that logo learning began its
correlation froze the whole window for good, while the exports behind it
carried on (2026-12-21; the stack showed blas_thread_shutdown_ under
__libc_fork, under glycin).  With one thread there is no pool to shut down.

It costs nothing worth having: the only large product is Chalkline's
correlation, 0.18 s on one thread against 0.05 s on twelve.
"""

import os


def use_one_thread():
    """Must run before anything imports numpy, which reads this once.

    Set outright, not as a default: a value from the user's environment would
    bring the freeze back.
    """
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
