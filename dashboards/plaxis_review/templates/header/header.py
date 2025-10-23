import os
from ipywidgets import Text, DatePicker, Dropdown, Image, Button, Label, Layout
from rhdhv_widgets import RhdhvHBox, RhdhvVBox

class DashboardHeader:
    """
    The `DashboardHeader` class provides a customizable header for dashboards.
    """

    def __init__(self):
        # Layouts
        description_layout_short = Layout(width="150px")
        description_layout_mid = Layout(width="200px")
        vbox_short = Layout(width="100px")
        vbox_mid = Layout(width="200px")
        vbox_long = Layout(width="300px")
        hbox_intro = Layout(height="160px", align_items="center", border_bottom="1px solid black")
        vbox_huge = Layout(width="1300px")

        # Styles
        rhdhv_blue_white = dict(button_color="#00577e", text_color="white")

        # Widgets
        self.project = Text(value="<PROJECT NAME>", placeholder="Type something", layout=description_layout_mid)
        self.project_number = Text(value="<PROJECT NUMBER>", placeholder="Type something", layout=description_layout_mid)
        self.description = Text(value="<DESCRIPTION>", placeholder="Type something", layout=description_layout_mid)
        self.language_wid = Dropdown(options=["English", "Nederlands"], value="English", layout=description_layout_short)
        self.date = DatePicker(layout=description_layout_mid)
        self.name = Text(value="<ADD YOUR NAME>", placeholder="Type something", layout=description_layout_mid)
        self.version = Text(value="<VERSION>", disabled=True, layout=description_layout_mid)

        self.run_calc_button = Button(description="Calculate", layout=description_layout_short, style=rhdhv_blue_white)
        self.reset_calc_button = Button(description="Reset", layout=description_layout_short, style=rhdhv_blue_white)

        # Load image
        with open(os.path.join("haskoning.png"), "rb") as image_filepath:
            image = image_filepath.read()
        self.logo = Image(value=image, format="png", width=300, height=75)

        # create title
        self.title = Label(value="Your Title Here")
        self.title.layout = Layout(width="99%", height="40px", border_bottom="1px solid black")
        self.title.style = {"font_size": "20px", "font_weight": "bold"}

        # Labels
        project_label = Label("Project:")
        project_number_label = Label("Project Number:")
        description_label = Label("Description:")
        date_label = Label("Date:")
        name_label = Label("Name:")
        version_label = Label("Version:")
        language_label = Label("Language:")

        # Create boxes
        intro_1 = RhdhvVBox([project_label, project_number_label, description_label], layout=vbox_mid)
        intro_2 = RhdhvVBox([self.project, self.project_number, self.description], layout=vbox_long)
        intro_3 = RhdhvVBox([date_label, name_label, version_label], layout=vbox_short)
        intro_4 = RhdhvVBox([self.date, self.name, self.version], layout=vbox_long)
        intro_5 = RhdhvVBox([language_label, Label(""), Label("")], layout=vbox_short)
        intro_6 = RhdhvVBox([self.language_wid, self.run_calc_button, self.reset_calc_button], layout=vbox_mid)

        self.intro_grid = RhdhvVBox(
            [
                self.title,
                RhdhvHBox([intro_1, intro_2, intro_3, intro_4, intro_5, intro_6, self.logo], layout=hbox_intro),
            ],
            layout=vbox_huge,
        )

    def display(self):
        """Display the intro grid."""
        from IPython.display import display
        display(self.intro_grid)

    def get_widget_values(self):
        """Get the current values of the widgets."""
        return {
            "project": self.project.value,
            "project_number": self.project_number.value,
            "description": self.description.value,
            "language": self.language_wid.value,
            "date": self.date.value,
            "name": self.name.value,
            "version": self.version.value,
        }

    def set_widget_values(self, **kwargs):
        """Set the values of the widgets."""
        if "project" in kwargs:
            self.project.value = kwargs["project"]
        if "project_number" in kwargs:
            self.project_number.value = kwargs["project_number"]
        if "description" in kwargs:
            self.description.value = kwargs["description"]
        if "language" in kwargs:
            self.language_wid.value = kwargs["language"]
        if "date" in kwargs:
            self.date.value = kwargs["date"]
        if "name" in kwargs:
            self.name.value = kwargs["name"]
        if "version" in kwargs:
            self.version.value = kwargs["version"]
        if "title" in kwargs:
            self.title.value = kwargs["title"]

