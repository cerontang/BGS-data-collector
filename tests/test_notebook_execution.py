import os
import re
from pathlib import Path
from unittest import TestCase

import git

ext = tuple([".ipynb"])


class TestNotebookExecution(TestCase):

    def setUp(self) -> None:
        repo = git.Repo('.', search_parent_directories=True)
        self.source_folder = Path(repo.working_tree_dir).joinpath("dashboards")

    def test_notebook_execution(self) -> None:
        """
        Ensure all notebooks have kernels reset and a clear output
        """
        for subdir, dirs, files in os.walk(self.source_folder):
            for file in files:
                with open(os.path.join(subdir, file), encoding='utf8') as f:
                    if str(os.path.join(subdir, file)).endswith(ext) and "checkpoint" not in str(os.path.join(subdir, file)):
                        lines = f.readlines()
                        for line in lines:
                            execution_count = re.search("execution_count", line, re.IGNORECASE)
                            for ec in [execution_count]:
                                if ec:
                                    self.assertTrue(ec.string.__contains__('null'), f"Kernel is not restarted and "
                                                                                    f"cleared in {file}")
