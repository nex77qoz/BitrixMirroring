from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / "install.sh"
# Load only input/domain helpers; never run installer entry point or system changes.
HELPERS = INSTALLER.read_text().split("ask_input() {", 1)[1].split("ask_optional() {", 1)[0]
HELPERS = "ask_input() {" + HELPERS


class InstallerDomainTestCase(unittest.TestCase):
    def run_domain(self, hostname="bot.example.com", nginx=None, answer="\n", config=""):
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / "nginx.conf"
            if nginx is not None:
                conf.write_text(nginx)
            script = """
set -euo pipefail
YELLOW='' RESET=''
print_ok() { :; }
print_info() { :; }
print_error() { :; }
hostname() { printf '%s' "$MOCK_HOSTNAME"; }
""" + HELPERS + "\n" + config + """
ask_server_domain
printf '\nRESULT=%s\n' "$DOMAIN"
"""
            result = subprocess.run(
                ["bash", "-c", script],
                env={"NGINX_CONF": str(conf), "MOCK_HOSTNAME": hostname},
                input=answer, text=True, capture_output=True, check=True,
            )
            return result.stdout.rsplit("RESULT=", 1)[1].strip()

    def test_fqdn_is_default_and_can_be_overridden(self):
        self.assertEqual(self.run_domain(), "bot.example.com")
        self.assertEqual(self.run_domain(answer="custom.example.org\n"), "custom.example.org")

    def test_nginx_has_priority_and_ignores_comments_and_placeholders(self):
        self.assertEqual(self.run_domain(nginx="""
# server_name commented.example.org;
server_name _ *.example.org;
server_name saved.example.org; # ignored.example.org
"""), "saved.example.org")

    def test_invalid_hostnames_require_manual_input(self):
        for hostname in ("localhost", "vps123", "127.0.0.1", "::1", "bot.local",
                         "bot.internal", "bot.localdomain", "-bad.example.com",
                         "bad..example.com", "bad_name.example.com", ""):
            with self.subTest(hostname=hostname):
                self.assertEqual(self.run_domain(hostname=hostname, answer="manual.example.org\n"),
                                 "manual.example.org")

    def test_trailing_dns_dot_is_removed(self):
        self.assertEqual(self.run_domain(hostname="bot.example.com."), "bot.example.com")

    def test_configured_values_skip_prompt(self):
        self.assertEqual(self.run_domain(config="DOMAIN=explicit.example.org", answer=""),
                         "explicit.example.org")
        self.assertEqual(self.run_domain(config="APP_DOMAIN=app.example.org", answer=""),
                         "app.example.org")
        self.assertEqual(self.run_domain(
            config="DOMAIN=explicit.example.org\nAPP_DOMAIN=app.example.org", answer=""),
            "explicit.example.org")

    def test_hostname_command_failure_falls_back_to_manual_input(self):
        self.assertEqual(self.run_domain(config="hostname() { return 1; }",
                                        answer="manual.example.org\n"), "manual.example.org")
