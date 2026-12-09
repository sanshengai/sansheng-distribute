import os,sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import alipay_list_guard as g
URL='https://c.alipay.com/page/content-creation/posts?appId=1'
def resp(rows):return {'stat':'ok','result':{'total':len(rows),'publishContents':rows}}
def row(i,t):return {'contentId':i,'title':t,'state':'已发布'}
M1='第 1 集：开篇';M10='第 10 集：进阶'
class SeriesMatch(unittest.TestCase):
    def test_default_and_env_prefix(self):
        self.assertEqual(g.title_key('EP01'),'EP01｜')
        with patch.dict(os.environ, {'SANSHENG_ALIPAY_SERIES_PREFIX': '「示例系列」'}):
            self.assertEqual(g.title_key('EP01'),'「示例系列」EP01｜')
            rs=[resp([row('a','「示例系列」EP01｜第一页')])]
            self.assertEqual(g.evaluate(URL,True,rs,'EP01')['status'],g.DUPLICATE)
    def test_new_series_match(self):
        rs=[resp([row('a','《系列乙 | 第 1 集：开篇》'),row('b','「示例系列」EP01｜第一页')])]
        self.assertEqual(g.evaluate(URL,True,rs,'B01',match=M1)['status'],g.DUPLICATE)
        self.assertEqual(g.evaluate(URL,True,rs,'B10',match=M10)['status'],g.CLEAR)
    def test_ep1_does_not_hit_ep10(self):
        rs=[resp([row('a','《系列乙 | 第 10 集：进阶》')])]
        self.assertEqual(g.evaluate(URL,True,rs,'B01',match=M1)['status'],g.CLEAR)
    def test_readback_and_series(self):
        rs=[resp([row('a','《系列乙 | 第 1 集：开篇》')])]
        self.assertEqual(g.evaluate(URL,True,rs,'B01',expected_new=1,match=M1)['status'],g.CLEAR)
        r=g.evaluate_series(URL,True,rs,['B01','B10'],matches={'B01':M1,'B10':M10})
        self.assertEqual(r['status'],g.DUPLICATE);self.assertEqual(len(r['per_ep']['B01']),1)
    def test_empty_match_rejected(self):
        with self.assertRaises(ValueError):g.title_key('B01','  ')
if __name__=='__main__':unittest.main()
