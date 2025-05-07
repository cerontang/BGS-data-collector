import re

from enum import Enum
from os import path
from IPython.core.display_functions import display
from ipywidgets import HTML


with open(path.join(path.dirname(__file__), "CSS", "styles.css"), "r") as file:
    # Read the contents of the styles.css file
    styles_css = file.read()

pattern = r"(\.[a-zA-Z0-9_-]+ \{[^}]+\})"
css_contents = re.findall(pattern, styles_css)

# Initialize a list to store the names of the CSS classes
style_names = []
for css_content in css_contents:
    updated_css_content = css_content.replace("\n", "").replace("    ", " ")
    # The display function is used to render HTML content in Jupyter notebooks.
    # By doing this, the CSS is injected into the notebook's DOM, allowing the styles
    # to be applied to the notebook's content.
    display(HTML(f"<style>{updated_css_content}</style>"))

    style_name = re.search(r"\.([^{ ]+)", updated_css_content)
    style_names.append(style_name.group(1))

StylesForWidgets = Enum("StylesForWidgets", {cls.upper(): cls for cls in style_names})
