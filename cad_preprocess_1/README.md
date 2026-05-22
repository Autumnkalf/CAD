# cad_preprocess_v5

这是基于 v33_fix1 主线收敛出来的稳定版。默认策略更保守，优先保证 DXF 能正常打开、定位标记不丢、图框保留、节点型材几何尽量正确。

## 默认保留内容
- PMI-Die
- XC-J
- LB
- Steel-Contour
- 材料编号
- WZ 图层中的型材编号文字
- 图框 0 层信息
- xx 图层中的定位标记 INSERT
- 保护块 A$C095D1121、尺寸分格点

## 默认删除或收紧
- BZ 上节点附近多余线框
- XC-T
- 型材填充
- 顶层 xx 普通虚线
- 普通块内的文字、尺寸、引线、属性、表格、WIPEOUT

## 与旧版的关键差异
- 默认不执行图层表 purge，这样更稳，不容易生成打不开的 DXF
- 默认不执行 cleanup
- 提供单节点和整合版两个 .bat 示例

## 推荐运行
### 单节点示例
双击 `run_v5_single.bat`，或在终端中运行它。

### 整合版示例
双击 `run_v5_detail.bat`，或在终端中运行它。

## 手动运行
```powershell
python run_preprocess.py --input "E:/yan0/幕墙设计/input/05.Detail 2026.03.18.dxf" --output "E:/yan0/幕墙设计/output/05.Detail 2026.03.18_v5.dxf" --save-stage --no-cleanup --verbose --keep-frame-info --frame-keep-layers "0"
```

### 只在确认输出稳定后，才建议打开图层表清理
```powershell
python run_preprocess.py ... --purge-unused-layers
```


## 当前默认删除层

JIAO、SCREW、INSUL、xx、ZX、SEAL、TC、USER-F，以及已有的 REV、REV_A、S-DIM、DIM、Defpoints、Center、XC-T、型材填充。

说明：xx 层的普通内容会删除，定位标记相关 INSERT 与保护块仍然保留。
