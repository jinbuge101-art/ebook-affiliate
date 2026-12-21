# -*- coding: utf-8 -*-
"""渲染模板自检。

为什么单独测：模板是整本电子书的骨架，一旦被误改（比如压缩时删了
某个函数），出书会成功但阅读器里翻页/搜索/目录全失效 —— 那种坏法
最难查，因为产物看起来是正常的。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

passed = 0
failed = []


def check(name, cond, detail=""):
    global passed
    if cond:
        passed += 1
        print("  [PASS] " + name)
    else:
        failed.append(name)
        print("  [FAIL] " + name + (" | " + detail if detail else ""))


def main():
    import ebook_tpl as T

    print("=" * 60)
    print("渲染模板自检")
    print("=" * 60)

    check("CSS 模板存在且够大", len(T.CSS_TPL) > 20000, "len=%d" % len(T.CSS_TPL))
    check("JS 模板存在且够大", len(T.JS_TPL) > 40000, "len=%d" % len(T.JS_TPL))
    check("HTML 模板存在且够大", len(T.HTML_TPL) > 3000, "len=%d" % len(T.HTML_TPL))

    # 阅读器的 11 个功能簇，少一个就是残废
    js_features = [
        ("搜索", "function bm25Score"),
        ("搜索面板", "searchPanel"),
        ("同步滚动", "syncCks"),
        ("目录", "buildToc"),
        ("翻页", "pageNext"),
        ("高亮", "saveHl"),
        ("问答", "qaAsk"),
        ("摘要", "digestMD"),
        ("分享卡", "drawShareCard"),
        ("主题", "applyTheme"),
        ("朗读", "toggleSpeak"),
    ]
    for label, frag in js_features:
        check("JS 含功能：%s" % label, frag in T.JS_TPL, frag)

    # 模板占位符必须存在，否则渲染出来是半成品。
    # 名字是实测出来的（__XXX__ 双下划线风格），不是猜的：
    # md2ebook.render() 逐个 .replace 这些 token，少一个就少一块内容。
    # 实测归属：__DATA__ / __VOLS__ 在 JS 模板里，其余在 HTML 模板里。
    # 别假设都在同一个模板 —— 猜错会得到一条假的失败告警。
    for ph, tpl, tpl_name in (
        ("__CSS__", T.HTML_TPL, "HTML"),
        ("__JS__", T.HTML_TPL, "HTML"),
        ("__DATA__", T.JS_TPL, "JS"),
        ("__VOLS__", T.JS_TPL, "JS"),
        ("__DATE__", T.HTML_TPL, "HTML"),
        ("__DAY__", T.HTML_TPL, "HTML"),
        ("__TOTAL__", T.HTML_TPL, "HTML"),
        ("__NVOL__", T.HTML_TPL, "HTML"),
    ):
        check("%s 模板含占位符 %s" % (tpl_name, ph), ph in tpl, ph)

    # __QR_LIB__ 是可选注入（没有二维码库时留空），只要求模板里有这个位子
    check("HTML 留了二维码库注入位", "__QR_LIB__" in T.HTML_TPL)

    # markdown 转换：中文、表格、代码块
    html = T.md_to_html("# 标题\n\n正文**加粗**。\n\n| A | B |\n|---|---|\n| 1 | 2 |\n")
    check("MD 转 HTML：标题", "<h1>" in html, html[:80])
    check("MD 转 HTML：加粗", "<strong>" in html)
    check("MD 转 HTML：表格", "<table>" in html)
    check("MD 转 HTML：中文不乱码", "正文" in html)

    # 复用同一个 Markdown 实例必须 reset，否则第二次转换会串味
    first = T.md_to_html("# 第一\n")
    second = T.md_to_html("# 第二\n")
    check("MD 实例可重复使用", "<h1>第二</h1>" in second and "第一" not in second,
          second[:60])

    # 不允许模板里残留开发机路径
    for tpl_name, tpl in (("CSS", T.CSS_TPL), ("JS", T.JS_TPL), ("HTML", T.HTML_TPL)):
        check("%s 无本机绝对路径" % tpl_name,
              "D:\\2016AI" not in tpl and "C:\\Users" not in tpl)

    print("-" * 60)
    if failed:
        print("失败 %d 项：%s" % (len(failed), "、".join(failed)))
        return 1
    print("全部通过，共 %d 项" % passed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
