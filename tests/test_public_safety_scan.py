import tempfile
import unittest
from pathlib import Path

from scripts.public_safety_scan import repository_paths, scan_text


class PublicSafetyScanTest(unittest.TestCase):
    def test_detects_constant_concatenated_real_path(self) -> None:
        source = 'ROOT = "/vol" + "ume3/private/media"'

        findings = scan_text(Path("fixture.py"), source)

        self.assertTrue(any(finding.kind == "real_path" for finding in findings))

    def test_detects_high_confidence_secret_in_python_comment(self) -> None:
        credential = "".join(["A1b2C3d4", "E5f6G7h8", "I9j0K1l2"])
        source = "# token = " + credential

        findings = scan_text(Path("fixture.py"), source)

        self.assertTrue(any(finding.kind == "secret" for finding in findings))

    def test_detects_high_confidence_secret_in_non_python_fixture(self) -> None:
        credential = "".join(["Z9y8X7w6", "V5u4T3s2", "R1q0P9o8"])
        source = '{"api_key": "' + credential + '"}'

        findings = scan_text(Path("fixture.json"), source)

        self.assertTrue(any(finding.kind == "secret" for finding in findings))

    def test_detects_known_provider_token_with_underscore(self) -> None:
        credential = "".join(["ghp_", "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8"])

        findings = scan_text(Path("fixture.txt"), credential)

        self.assertTrue(any(finding.kind == "secret" for finding in findings))

    def test_repository_paths_include_nested_data_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "tests" / "data" / "response.json"
            fixture.parent.mkdir(parents=True)
            fixture.write_text("{}", encoding="utf-8")

            paths = repository_paths(root)

        self.assertIn(fixture, paths)

    def test_allows_documented_placeholders(self) -> None:
        source = "\n".join(
            [
                "token=replace-with-token",
                'api_key: "example-api-key"',
                "password=placeholder-password",
                "authorization=Bearer local-test-token",
                'cookie: "secret-token"',
                'source_path: "/example-source/TV/Demo.S01"',
            ]
        )

        self.assertEqual(scan_text(Path("fixture.yml"), source), [])


if __name__ == "__main__":
    unittest.main()
