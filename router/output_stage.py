"""Stage each attempt's collected outputs until that attempt is reported."""

import os


class OutputStage:
    def __init__(self, parent, job, root, env_pulls):
        self.directory = os.path.join(parent, job)
        self.root = os.path.join(self.directory, "work")
        self.destination = root
        self.env = []
        os.makedirs(self.root, exist_ok=True)
        for index, (remote, local, is_file) in enumerate(env_pulls):
            path = os.path.join(self.directory, "env", str(index), "file" if is_file else "dir")
            self.env.append((remote, path, is_file, local))
