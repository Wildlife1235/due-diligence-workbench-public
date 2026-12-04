"""Recover ruled financial cells before discarding OCR coordinates (local preview only)."""
import bisect
import re
from PIL import Image, ImageFilter
from .validation import number


def groups(values):
    runs=[]
    for value in values:
        if not runs or value>runs[-1][-1]+2:runs.append([value])
        else:runs[-1].append(value)
    return [round(sum(run)/len(run)) for run in runs]


def financial_grid(path):
    with Image.open(path) as original:
        image=original.convert('L');image.thumbnail((1100,1600))
    w,h=image.size
    try:
        import numpy as np
    except ImportError:
        np = None
    horizontal=image.filter(ImageFilter.MinFilter(3))
    if np is not None:
        h_arr=np.asarray(horizontal)
        ys=groups(np.flatnonzero((h_arr<180).sum(axis=1)>w*.65).tolist())
    else:
        ys=groups([y for y in range(h) if sum(v<180 for v in horizontal.crop((0,y,w,y+1)).getdata())>w*.65])
    # Ignore the scanned paper border and require a repeated, regular table.
    ys=[y for y in ys if h*.07<y<h*.94]
    if len(ys)<12:return None
    top,bottom=ys[0],ys[-1]
    dilated=image.filter(ImageFilter.MinFilter(5))
    if np is not None:
        d_arr=np.asarray(dilated)[top:bottom,:]
        xs=groups(np.flatnonzero((d_arr<160).sum(axis=0)>(bottom-top)*.92).tolist())
        xs=[x for x in xs if w*.02<x<w*.98]
        top_row=np.asarray(image)[top,:]
        dark=[int(x) for x in np.flatnonzero(top_row<160) if w*.02<x<w*.98]
    else:
        xs=groups([x for x in range(w) if sum(v<160 for v in dilated.crop((x,top,x+1,bottom)).getdata())>(bottom-top)*.92])
        xs=[x for x in xs if w*.02<x<w*.98]
        # A slightly skewed outer border may not survive the vertical vote.
        dark=[x for x,v in enumerate(image.crop((0,top,w,top+1)).getdata()) if v<160 and w*.02<x<w*.98]
    if dark and xs and min(dark)<xs[0]-w*.03:xs.insert(0,min(dark))
    if dark and xs and max(dark)>xs[-1]+w*.03:xs.append(max(dark))
    if len(xs) not in {4,5,7,9}:return None
    return [x/w for x in xs],[y/h for y in ys]


def place(boxes,xs,ys):
    rows=[[[] for _ in xs[:-1]] for _ in ys[:-1]]
    for box in sorted(boxes,key=lambda b:(-(b['y']+b['h']/2),b['x'])):
        x=box['x']+box['w']/2;y=1-box['y']-box['h']/2
        col=bisect.bisect_right(xs,x)-1;row=bisect.bisect_right(ys,y)-1
        if 0<=row<len(rows) and 0<=col<len(rows[row]):rows[row][col].append(box['text'].strip())
    return [[('OCR待核（'+' / '.join(cell)+'）') if len(cell)>1 and all(number(v) is not None for v in cell) else ''.join(cell) for cell in row] for row in rows]


async def financial_text(path,boxes,recognize,*,skip_crops=False):
    raw='\n'.join(b['text'] for b in boxes)
    if not re.search(r'资产负债表|利润表|现金流量表',raw[:250]):return None
    grid=financial_grid(path)
    if not grid:return None
    xs,ys=grid;whole=place(boxes,xs,ys)
    if skip_crops:
        primary=[b['text'] for b in boxes if 1-b['y']-b['h']/2<ys[0]]
        return '\n'.join(primary)+'\n'+'\n'.join(' | '.join(row) for row in whole)+'\n原始整页OCR：\n'+raw
    with Image.open(path) as image:
        w,h=image.size
        # Cropping prevents Vision's whole-page downsampling from losing small dates/units.
        header=path.with_name(path.stem+'-table-header.png')
        image.crop((0,0,w,round(ys[0]*h))).resize((w*2,round(ys[0]*h)*2)).save(header)
        head=await recognize(header)
        columns=[]
        for c,(left,right) in enumerate(zip(xs,xs[1:])):
            box=(round(left*w)+2,round(ys[0]*h),round(right*w)-1,round(ys[-1]*h))
            if box[2]<=box[0]:return None
            crop=path.with_name(path.stem+f'-table-column-{c}.png')
            image.crop(box).resize(((box[2]-box[0])*2,(box[3]-box[1])*2)).save(crop)
            found=await recognize(crop)
            for item in found:
                item['x']=(box[0]+item['x']*(box[2]-box[0]))/w
                item['w']*= (box[2]-box[0])/w
                item['y']=1-(box[3]-item['y']*(box[3]-box[1]))/h
                item['h']*= (box[3]-box[1])/h
            columns.extend(found)
    cropped=place(columns,xs,ys)
    numeric=lambda s:bool(re.fullmatch(r'[+-]?\d+(?:\.\d+)?',re.sub(r'[\s,，]','',s)))
    for r,row in enumerate(cropped):
        for c,value in enumerate(row):
            old=whole[r][c]
            if not value:row[c]=old
            elif r>0 and c%4==0 and len(xs) in {5,9} and old and not numeric(old):
                # Full-page OCR retains word context; column crops recover cell values.
                row[c]=old
            elif numeric(value) and numeric(old) and number(value)!=number(old):
                row[c]=f'OCR待核（{old} / {value}）'
    primary=[b['text'] for b in boxes if 1-b['y']-b['h']/2<ys[0]]
    # Enlarge only missing metadata. Replacing already readable long company
    # names with a crop's OCR caused new errors while fixing the small date.
    for pattern in (r'资产负债表|利润表|现金流量表',r'(?:单位名称|编制单位)[：:]',
                    r'20\d{2}\s*年\s*\d{1,2}\s*月',r'单位[：:]\s*(?:元|千元|万元)'):
        if not any(re.search(pattern,line) for line in primary):
            primary.extend(b['text'] for b in head if re.search(pattern,b['text']))
    return '\n'.join(primary)+'\n'+'\n'.join(' | '.join(row) for row in cropped)+'\n原始整页OCR：\n'+raw


def shareholder_text(path,boxes):
    """Join wrapped text inside ruled shareholder cells; never join across columns."""
    def kind(text):
        text=re.sub(r'[\s（(][%％][）)]|\s+', '', text).replace('（','(').replace('）',')')
        if text in {'股东名称','股东姓名','股东姓名或名称','股东(发起人)名称','股东(发起人)'}:return '股东名称'
        if text in {'出资比例','持股比例','占股比例'}:return '出资比例'
        return text
    anchor=next((b for b in boxes if kind(b['text'])=='股东名称'),None)
    if not anchor or not any(kind(b['text'])=='出资比例' for b in boxes):return None
    center=1-anchor['y']-anchor['h']/2
    following=[1-b['y']-b['h']/2 for b in boxes if re.match(r'第[一二三四五六七八九十]+条',b['text']) and 1-b['y']-b['h']/2>center]
    if not following:return None
    end=min(following)
    with Image.open(path) as original:
        image=original.convert('L');image.thumbnail((1100,1600))
    w,h=image.size
    try:
        import numpy as np
    except ImportError:
        np = None
    y_start,y_end=max(0,round((center-.06)*h)),min(h,round(end*h))
    if np is not None:
        arr=np.asarray(image)
        ys=groups((y_start+np.flatnonzero((arr[y_start:y_end,:]<170).sum(axis=1)>w*.45)).tolist())
    else:
        ys=groups([y for y in range(y_start,y_end)
                   if sum(v<170 for v in image.crop((0,y,w,y+1)).getdata())>w*.45])
    before=[y for y in ys if y/h<center]
    if not before:return None
    ys=[y for y in ys if y>=max(before)]
    if len(ys)<3:return None
    top,bottom=ys[0],ys[-1];dilated=image.filter(ImageFilter.MinFilter(3))
    if np is not None:
        d_arr=np.asarray(dilated)[top:bottom,:]
        xs=groups(np.flatnonzero((d_arr<170).sum(axis=0)>(bottom-top)*.94).tolist())
    else:
        xs=groups([x for x in range(w) if sum(v<170 for v in dilated.crop((x,top,x+1,bottom)).getdata())>(bottom-top)*.94])
    xs=[x for x in xs if w*.03<x<w*.97]
    if not 4<=len(xs)<=9:return None
    rows=place(boxes,[x/w for x in xs],[y/h for y in ys])
    if '股东名称' not in [kind(x) for x in rows[0]] or '出资比例' not in [kind(x) for x in rows[0]]:return None
    return '\n'.join(b['text'] for b in boxes)+'\n股东表（按单元格位置整理）：\n'+'\n'.join(' | '.join(r) for r in rows)
