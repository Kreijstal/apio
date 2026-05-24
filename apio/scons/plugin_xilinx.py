# -*- coding: utf-8 -*-
# -- This file is part of the Apio project
# -- License GPLv2

"""Apio scons plugin for the Xilinx 7-series openXC7 flow."""

# pylint: disable=duplicate-code

import os
from pathlib import Path
from SCons.Script import Builder
from SCons.Builder import BuilderBase
from apio.common.common_util import SRC_SUFFIXES
from apio.scons.apio_env import ApioEnv
from apio.scons.plugin_base import PluginBase, ArchPluginInfo
from apio.scons.plugin_util import (
    verilator_lint_action,
    has_testbench_name,
    announce_testbench_action,
    source_files_issue_scanner_action,
    iverilog_action,
    basename,
    make_verilator_config_builder,
    get_define_flags,
)


class PluginXilinx(PluginBase):
    """Apio scons plugin for Xilinx 7-series devices via openXC7."""

    def __init__(self, apio_env: ApioEnv):
        # -- Call parent constructor.
        super().__init__(apio_env)

        # -- Cache values.
        yosys_path = Path(apio_env.params.environment.yosys_path)
        self.yosys_lib_dir = yosys_path / "xilinx"
        self.sim_lib_files = [
            yosys_path / "xilinx" / "cells_sim.v",
            yosys_path / "xilinx" / "cells_xtra.v",
        ]
        self.lint_lib_files = [yosys_path / "xilinx" / "cells_sim.v"]

    def plugin_info(self) -> ArchPluginInfo:
        """Return plugin specific parameters."""
        return ArchPluginInfo(
            constrains_file_suffix=".xdc",
            pnr_file_suffix=".fasm",
            bitstream_file_suffix=".bit",
            clk_name_index=0,
        )

    def _openxc7_root(self) -> Path:
        """Returns the openXC7 tool package root, if provided."""
        return Path(os.environ.get("APIO_OPENXC7_ROOT", ""))

    def _chipdb_path(self) -> Path:
        """Returns the nextpnr-xilinx chipdb path."""
        params = self.apio_env.params.fpga_info.xilinx_params
        override = os.environ.get("OPENXC7_CHIPDB")
        if override:
            return Path(override)
        return self._openxc7_root() / "source-chipdb" / f"{params.chipdb}.bin"

    def _prjxray_db_root(self) -> Path:
        """Returns the Project X-Ray database root."""
        params = self.apio_env.params.fpga_info.xilinx_params
        override = os.environ.get("PRJXRAY_DB_ROOT")
        if override:
            return Path(override)
        return (
            self._openxc7_root()
            / "source-prefix"
            / "share"
            / "nextpnr"
            / "prjxray-db"
            / params.prjxray_db
        )

    def _part_yaml(self) -> Path:
        """Returns the Project X-Ray part yaml path."""
        params = self.apio_env.params.fpga_info.xilinx_params
        override = os.environ.get("OPENXC7_PART_YAML")
        if override:
            return Path(override)
        return self._prjxray_db_root() / params.part_yaml / "part.yaml"

    # @overrides
    def synth_builder(self) -> BuilderBase:
        """Creates and returns the synth builder."""

        # -- Keep short references.
        apio_env = self.apio_env
        params = apio_env.params
        xilinx_params = params.fpga_info.xilinx_params

        # -- The yosys synth builder.
        return Builder(
            action=(
                'yosys -p "read_verilog -lib +/xilinx/cells_sim.v '
                "+/xilinx/cells_xtra.v; read_verilog -sv $SOURCES; "
                'synth_xilinx -family {0} -top {1} -json $TARGET {2}" '
                "{3} -DSYNTHESIZE {4}"
            ).format(
                xilinx_params.yosys_family,
                params.apio_env_params.top_module,
                " ".join(params.apio_env_params.yosys_extra_options),
                "" if params.verbosity.all or params.verbosity.synth else "-q",
                get_define_flags(apio_env),
            ),
            suffix=".json",
            src_suffix=SRC_SUFFIXES,
            source_scanner=self.verilog_src_scanner,
        )

    # @overrides
    def pnr_builder(self) -> BuilderBase:
        """Creates and returns the pnr builder."""

        # -- Keep short references.
        apio_env = self.apio_env
        params = apio_env.params

        # -- We use an emitter to add to the builder a second output file.
        def emitter(target, source, env):
            _ = (source, env)  # Unused
            target.append(apio_env.target + ".routed.json")
            return target, source

        # -- Create the builder.
        return Builder(
            action=(
                "nextpnr-xilinx --chipdb {0} --json $SOURCE "
                "--write {1} --fasm $TARGET --xdc {2} "
                "{3} {4} {5}"
            ).format(
                self._chipdb_path(),
                apio_env.target + ".routed.json",
                self.constrain_file(),
                "" if params.verbosity.all or params.verbosity.pnr else "-q",
                "--gui" if params.nextpnr_gui else "",
                " ".join(params.apio_env_params.nextpnr_extra_options),
            ),
            suffix=".fasm",
            src_suffix=".json",
            emitter=emitter,
        )

    # @overrides
    def bitstream_builder(self) -> BuilderBase:
        """Creates and returns the bitstream builder."""

        apio_env = self.apio_env
        part_num = apio_env.params.fpga_info.part_num.lower()
        frames_file = apio_env.target + ".frames"

        return Builder(
            action=[
                "fasm2frames --db-root {0} --part {1} $SOURCE {2}".format(
                    self._prjxray_db_root(),
                    part_num,
                    frames_file,
                ),
                "xc7frames2bit --part_file {0} --part_name {1} "
                "--frm_file {2} --output_file $TARGET".format(
                    self._part_yaml(),
                    part_num,
                    frames_file,
                ),
            ],
            suffix=".bit",
            src_suffix=".fasm",
        )

    # @overrides
    def testbench_compile_builder(self) -> BuilderBase:
        """Creates and returns the testbench compile builder."""
        # -- Keep short references.
        apio_env = self.apio_env
        params = apio_env.params

        # -- Sanity checks
        assert apio_env.targeting_one_of("sim", "test")
        assert params.target.HasField("sim") or params.target.HasField("test")

        # -- We use a generator because we need a different action
        # -- string for sim and test.
        def action_generator(target, source, env, for_signature):
            _ = (source, env, for_signature)  # Unused
            # Extract testbench name from target file name.
            testbench_file = str(target[0])
            assert has_testbench_name(testbench_file), testbench_file
            testbench_name = basename(testbench_file)

            # Construct the actions list.
            action = [
                # -- Print a testbench title.
                announce_testbench_action(),
                # -- Scan source files for issues.
                source_files_issue_scanner_action(),
                # -- Perform the actual test or sim compilation.
                iverilog_action(
                    apio_env,
                    verbose=params.verbosity.all,
                    vcd_output_name=testbench_name,
                    is_interactive=apio_env.targeting_one_of("sim"),
                    lib_dirs=[self.yosys_lib_dir],
                    lib_files=self.sim_lib_files,
                ),
            ]
            return action

        # -- The testbench compiler builder.
        return Builder(
            # -- Dynamic action string generator.
            generator=action_generator,
            suffix=".out",
            src_suffix=SRC_SUFFIXES,
            source_scanner=self.verilog_src_scanner,
        )

    # @overrides
    def lint_config_builder(self) -> BuilderBase:
        """Creates and returns the lint config builder."""

        # -- Sanity checks
        assert self.apio_env.targeting_one_of("lint")

        # -- Make the builder.
        return make_verilator_config_builder(
            self.yosys_lib_dir,
            rules_to_supress=[],
        )

    # @overrides
    def lint_builder(self) -> BuilderBase:
        """Creates and returns the lint builder."""

        return Builder(
            action=verilator_lint_action(
                self.apio_env,
                lib_dirs=[self.yosys_lib_dir],
                lib_files=self.lint_lib_files,
            ),
            src_suffix=SRC_SUFFIXES,
            source_scanner=self.verilog_src_scanner,
        )
