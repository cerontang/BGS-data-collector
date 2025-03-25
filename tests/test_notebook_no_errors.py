import os
from pathlib import Path
from unittest import TestCase
import nbformat
from nbconvert.preprocessors import ExecutePreprocessor, CellExecutionError
import git

ext = tuple([".ipynb"])


class TestNotebookExecution(TestCase):

    def setUp(self) -> None:
        repo = git.Repo('.', search_parent_directories=True)
        self.source_folder = Path(repo.working_tree_dir).joinpath("dashboards")

    def test_notebook_no_errors(self) -> None:
        """
        Ensure all notebooks run without errors
        """
        for subdir, dirs, files in os.walk(self.source_folder):
            for file in files:
                with open(os.path.join(subdir, file), encoding='utf8') as f:
                    if str(os.path.join(subdir, file)).endswith(ext) and "checkpoint" not in str(os.path.join(subdir, file)):
                        nb = nbformat.read(f, as_version=4)
                        execute = ExecutePreprocessor(timeout=300)
                        try:
                            execute.preprocess(nb, {'metadata': {'path': subdir}})
                        except CellExecutionError as error:
                            self.fail(f"There was an error executing notebook {str(os.path.join(subdir, file))}: {str(error)}")
