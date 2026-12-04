import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import age
import inventory


class InventoryAddHostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.index = self.root / "hosts" / "default.nix"
        self.index.parent.mkdir()
        self.index.write_text(
            "{\n"
            "  nixos = {\n"
            "    existing = {\n"
            "      path = ./existing;\n"
            "    };\n"
            "  };\n"
            "  system = {};\n"
            "}\n"
        )

    def add_host(self, host, kind, **options):
        args = {
            "host": host,
            "kind": kind,
            "system": None,
            "target_host": "",
            "target_port": 2234,
            "target_user": "root",
            "tag": [],
            "image": False,
            "from_template": False,
        }
        args.update(options)
        with patch.object(inventory, "repo_root", return_value=self.root), patch("builtins.print"):
            inventory.cmd_inventory_add_host(SimpleNamespace(**args), {})
        return (self.index.parent / host / "default.nix").read_text()

    def test_server_scaffold_records_arm_system_and_requires_hardware(self):
        module = self.add_host("example-server", "server", system="aarch64-linux", target_port=2222)
        index = self.index.read_text()
        self.assertIn('\n    example-server = {\n      system = "aarch64-linux";\n', index)
        self.assertIn('\n        targetHost = "example-server";\n        targetPort = 2222;', index)
        self.assertTrue(index.endswith("    };\n  };\n  system = {};\n}\n"))
        self.assertEqual(inventory._parse_nixos_host_names(index), ["existing", "example-server"])
        self.assertIn("nixosModules.profiles-server", module)
        self.assertIn("nixosModules.monitoring-komari-agent", module)
        self.assertIn("lib.optional hasHardwareConfig ./hardware-configuration.nix", module)
        self.assertIn("assertion = hasHardwareConfig;", module)
        self.assertIn("port = 2222;", module)
        for unwanted in ("disko", "xray", "boot.loader", "fileSystems", "sops"):
            self.assertNotIn(unwanted, module)
        host_dir = self.index.parent / "example-server"
        self.assertFalse((host_dir / "hardware-configuration.nix").exists())
        self.assertFalse((self.root / "secrets" / "example-server.yaml").exists())

    def test_empty_inline_index_keeps_closing_indentation(self):
        self.index.write_text("{\n  nixos = {};\n}\n")
        self.add_host("example-server", "server")
        index = self.index.read_text()
        self.assertTrue(index.startswith("{\n  nixos = {\n    example-server = {\n"))
        self.assertTrue(index.endswith("    };\n  };\n}\n"))
        self.assertNotIn("system =", index)

    def test_proxy_and_image_can_still_use_their_templates(self):
        proxy = self.add_host("example-proxy", "proxy", from_template=True)
        image = self.add_host("example-image", "image", from_template=True)
        self.assertIn("nixosModules.proxy-xray", proxy)
        self.assertIn("../../secrets/example-proxy.yaml", proxy)
        self.assertFalse((self.root / "secrets" / "example-proxy.yaml").exists())
        self.assertIn("inputs.disko.nixosModules.disko", image)
        self.assertIn("devices.disk.main", image)
        self.assertIn("\n    example-image = {\n      image = true;\n", self.index.read_text())


class InventoryAgeCreateTests(unittest.TestCase):
    def test_create_skips_decrypt_only_for_missing_or_exact_legacy_scaffold(self):
        legacy = (
            b"# Create with: sops secrets/example-host.yaml\n"
            b"# or: nix run .#fleet -- age create example-host\n"
        )
        args = SimpleNamespace(target="example-host.token", age_command="create")
        for contents in (None, legacy, legacy + b"# operator note\n", b"other: ENC[...]\n"):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "secrets" / "example-host.yaml"
                path.parent.mkdir()
                if contents is not None:
                    path.write_bytes(contents)
                with (
                    patch.object(age, "repo_root", return_value=root),
                    patch.object(age, "_load", return_value={"other": "existing"}) as load,
                    patch.object(age, "_read_new_value", return_value="new value"),
                    patch.object(age, "_save") as save,
                    patch("builtins.print"),
                ):
                    age.cmd_age(args, {})
                if contents in (None, legacy):
                    load.assert_not_called()
                    save.assert_called_once_with(path, {"token": "new value"}, {})
                else:
                    load.assert_called_once_with(path, {})
                    save.assert_called_once_with(path, {"other": "existing", "token": "new value"}, {})
