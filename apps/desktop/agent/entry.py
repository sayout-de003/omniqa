"""Start of the packaged tester. The same commands as `omniqa`."""

from multiprocessing import freeze_support

from omniqa_cli.main import app

if __name__ == "__main__":
    freeze_support()
    app()
