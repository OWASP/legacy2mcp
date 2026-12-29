"""Synthetic offline controls for the initial COBOL entry-point slice."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from legacy2mcp.analysis.analyzers.cobol import COBOLAnalyzer, _tokenize
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile


def _card(text, number=0, indicator=" "):
    return f"{number:06d}{indicator}{text}"


def _source(*body):
    return "\n".join([
        _card("IDENTIFICATION DIVISION.", 100),
        _card("PROGRAM-ID. DEMO.", 200),
        _card("PROCEDURE DIVISION.", 300),
        *body,
    ]) + "\n"


def _analyze(text, rel="demo.cbl"):
    return COBOLAnalyzer().analyze(SourceFile(Path(rel), rel, "cobol"), text)


class TestCOBOLSlice(TestCase):
    def test_extension_mapping(self):
        for ext in (".cbl", ".cob", ".cpy"):
            self.assertEqual(LANGUAGE_BY_EXT[ext], "cobol")
        self.assertNotIn(".jcl", LANGUAGE_BY_EXT)

    def test_single_receive_entry_and_line(self):
        result = _analyze(_source(
            _card("    exec cics receive", 400),
            _card("    map('MENU') end-exec.", 500),
            _card("    EXEC CICS RECEIVE MAP('NEXT') END-EXEC.", 600),
        ))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual(len(result.entry_points), 1)
        entry = result.entry_points[0]
        self.assertEqual((entry.kind, entry.framework, entry.handler, entry.line),
                         ("message_handler", "cics", "demo.cbl::DEMO", 4))
        self.assertEqual(result.module.functions[0].qualname, "DEMO")
        effect = result.module.functions[0].side_effects[0]
        self.assertEqual((effect.kind, effect.op), ("unresolved", "unknown"))

    def test_sequence_columns_and_comments(self):
        comment = _card("EXEC CICS RECEIVE MAP('X') END-EXEC.", 400, "*")
        identification = _card("    CONTINUE.", 500).ljust(72) + "EXEC CICS RECEIVE MAP('X') END-EXEC."
        result = _analyze(_source(comment, identification,
                                  _card("    CONTINUE. *> EXEC CICS RECEIVE MAP('X') END-EXEC.", 600)))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual(result.entry_points, [])

    def test_quoted_commands_and_doubled_delimiters(self):
        result = _analyze(_source(_card('    DISPLAY "EXEC CICS RECEIVE MAP(' +
                                        "'X') END-EXEC" + '".'),
                                  _card("    DISPLAY 'don''t execute'.")))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual(result.entry_points, [])

    def test_send_map_is_not_an_entry(self):
        result = _analyze(_source(_card("    EXEC CICS SEND MAP('MENU') END-EXEC.")))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual(result.entry_points, [])

    def test_split_word_retains_start_line(self):
        result = _analyze(_source(_card("    EXEC CICS RECE"),
                                  _card("    IVE MAP('MENU') END-EXEC.", indicator="-")))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual(result.entry_points[0].line, 4)
        token = next(t for t in _tokenize(_source(
            _card("    EXEC CICS RECE"),
            _card("    IVE MAP('MENU') END-EXEC.", indicator="-"))) if t.value == "RECEIVE")
        self.assertEqual(token.line, 4)

    def test_continued_literal_stays_opaque(self):
        result = _analyze(_source(_card("    DISPLAY 'EXEC CICS RECEIVE"),
                                  _card("    ' MAP(X) END-EXEC'.", indicator="-"),
                                  _card("    EXEC CICS RECEIVE MAP('Y') END-EXEC.")))
        self.assertIsNone(result.module.parse_error)
        self.assertEqual([entry.line for entry in result.entry_points], [6])

    def test_free_format_not_guessed(self):
        result = _analyze(_source(_card(">>SOURCE FORMAT FREE")))
        self.assertIn("Free format", result.module.parse_error)
        self.assertEqual(result.entry_points, [])

    def test_malformed_sources_are_reported(self):
        for card in (_card("    DISPLAY 'unfinished"),
                     _card("    EXEC CICS RECEIVE MAP('X')"),
                     _card("    CONTINUE.", indicator="D"),
                     _card("    DISPLAY\t'X'."),
                     _card("    COPY XX REPLACING ==A== BY ==B==.")):
            with self.subTest(card=card):
                result = _analyze(_source(card))
                self.assertIsNotNone(result.module.parse_error)
                self.assertEqual(result.entry_points, [])

    def test_copybooks_are_not_claimed(self):
        result = _analyze(_source(_card("    CONTINUE.")), "COPY.CPY")
        self.assertIn("Copybook", result.module.parse_error)
        self.assertEqual(result.entry_points, [])

    def test_nested_program_not_guessed(self):
        result = _analyze(_source(_card("PROGRAM-ID. NESTED.")))
        self.assertIn("exactly one PROGRAM-ID", result.module.parse_error)
        self.assertEqual(result.entry_points, [])


class TestCOBOLPipeline(TestCase):
    def test_registered_entry_remains_incomplete(self):
        from legacy2mcp.analysis.pipeline import run_analysis

        with TemporaryDirectory() as name:
            p = Path(name) / "DEMO.CBL"
            p.write_text(_source(_card("    EXEC CICS RECEIVE MAP('MENU') END-EXEC.")), encoding="utf-8")
            result = run_analysis(name)
        self.assertEqual(len(result.entry_points), 1)
        self.assertEqual(len(result.flows), 1)
        self.assertNotEqual(result.flows[0].risk, "read_only")
        self.assertIsNone(result.flows[0].authenticated)
        self.assertEqual(result.tools, [])
