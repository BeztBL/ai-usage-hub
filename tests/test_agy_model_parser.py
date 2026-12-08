import collections
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch
import sys
sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def event(model, kind='USER_INPUT', source='USER_EXPLICIT'):
    return {'type': kind, 'source': source, 'content': '<USER_REQUEST>test</USER_REQUEST>\n<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to ' + model + '. No need to comment on this change.\n</USER_SETTINGS_CHANGE>'}

class ParserRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = load('engine_under_test', ROOT / 'engine.py')
    def test_selection_and_decimal_version(self):
        for name in ['Gemini 4 Carbon (High)', 'Claude Opus 5.5 (High)', 'google/gemini-4-carbon']:
            self.assertEqual(self.engine.agy_selected_model(event(name)), name)

    def test_code_and_quoted_notifications_are_ignored(self):
        code = {'type':'GENERIC', 'source':'MODEL', 'content':'285: if "Model Selection" in mline and " to " in mline:'}
        self.assertIsNone(self.engine.agy_selected_model(code))
        self.assertIsNone(self.engine.agy_selected_model(event('Fake Model', 'GENERIC', 'MODEL')))
        quoted = event('Fake Model')['content']
        user = {'type':'USER_INPUT', 'source':'USER_EXPLICIT', 'content':'<USER_REQUEST>' + quoted + '</USER_REQUEST>'}
        self.assertIsNone(self.engine.agy_selected_model(user))
        self.assertIsNone(self.engine.agy_selected_model({'type':'USER_INPUT','source':'USER_EXPLICIT','content':'The user changed setting `Model Selection` from None to Fake Model.'}))

    def test_switches_apply_in_order(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td)/'transcript.jsonl'
            records=[event('Gemini 4 Carbon (High)'), {'input_tokens':10,'step_index':1}, {'type':'GENERIC','source':'MODEL','content':'if "Model Selection" in mline and " to " in mline:'}, {'input_tokens':20,'step_index':3},event('Claude Opus 5.5 (High)'),{'input_tokens':30,'step_index':5}]
            path.write_text(''.join(json.dumps(r)+'\n' for r in records), encoding='utf-8')
            parsed=self.engine.parse_agy_file(str(path),'test',path.stat().st_size,path.stat().st_mtime)
            self.assertEqual([s['m'] for s in parsed['steps']],['Gemini 4 Carbon (High)','Gemini 4 Carbon (High)','Claude Opus 5.5 (High)'])

    def test_cache_migrates_once_and_retains_archives(self):
        e=self.engine
        with tempfile.TemporaryDirectory() as td:
            root=pathlib.Path(td); brain=root/'brain'; path=brain/'live'/'.system_generated'/'logs'/'transcript.jsonl'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(event('Gemini 4 Carbon (High)'))+'\n'+json.dumps({'input_tokens':10,'step_index':1})+'\n', encoding='utf-8')
            live=e.parse_agy_file(str(path),'live',path.stat().st_size,path.stat().st_mtime)
            live.pop('parserVersion'); live['steps'][0]['m']='" in mline:'
            archived={'id':'agy:archived','app':'agy','steps':[{'k':'old','m':'Retained','in':123,'cr':0,'cw':0,'out':0}]}
            # Surviving historical steps must be preserved if a transcript was truncated.
            live['steps'].append({'k':'historical','m':'Retained','in':17,'cr':0,'cw':0,'out':0})
            ledger=root/'ledger.json'; ledger.write_text(json.dumps({'version':2,'conversations':{'agy:live':live,'agy:archived':archived}}), encoding='utf-8')
            with patch.multiple(e,BASE_DIR=str(root),BRAIN_DIR=str(brain),LEDGER_V2_PATH=str(ledger),LEDGER_LOCK_PATH=str(root/'.lock'),CLAUDE_DIR=str(root/'absent'),HOME=str(root)),patch.object(e,'sync_codex_entries',return_value=False),patch.object(e,'sync_dsh_entries',return_value=False),patch.object(e,'sync_gemini_entries',return_value=False):
                convs,ids=e.sync_all_sources()
                self.assertEqual(convs['agy:live']['steps'][0]['m'],'Gemini 4 Carbon (High)')
                self.assertEqual(convs['agy:archived'],archived)
                self.assertEqual(len(convs['agy:live']['steps']),2)
                with patch.object(e,'parse_agy_file',side_effect=AssertionError('unnecessary reparse')):
                    e.sync_all_sources()

if __name__ == '__main__':
    unittest.main()
