"""Keep the OBS-only viewing choice visible alongside the source controls."""
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


class ObsLiveGuidanceTests(unittest.TestCase):
    def test_live_choice_is_visible_near_obs_source_and_in_guide(self):
        html = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        controls = html[html.index('id="obsControl"'):html.index('<summary>OBS setup</summary>')]
        self.assertIn('Live is optional for the OBS Media Source', controls)
        self.assertIn('turn Live off while the OBS source keeps streaming', controls)

        guide = (ROOT / 'docs/obs-headset-source.md').read_text(encoding='utf-8')
        self.assertIn('**Live** view is optional for the built-in OBS Media Source', guide)
        self.assertIn('turn **Live** off while the OBS source keeps streaming', guide)
        self.assertIn('Capture** of the Frame Control window instead, keep **Live** on', guide)


if __name__ == '__main__':
    unittest.main()
