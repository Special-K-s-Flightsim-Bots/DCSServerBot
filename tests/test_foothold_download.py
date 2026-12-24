import unittest

from plugins.foothold.missions import _download_name


class FootholdDownloadNameTests(unittest.TestCase):
    def test_normandy_prefix_already_identifies_the_era(self):
        name = "WWII_Normandy_Foothold_6.7.5.miz"
        self.assertEqual(_download_name(name, "WW2"), name)

    def test_other_missions_still_get_the_config_era(self):
        self.assertEqual(_download_name("Foothold_6.7.5.miz", "WW2"), "Foothold_6.7.5_WW2.miz")
        self.assertEqual(_download_name("Foothold_CA_6.7.5_Modern.miz", "Coldwar"), "Foothold_CA_6.7.5_Coldwar.miz")
