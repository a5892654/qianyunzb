"""blender -b -t 6 --factory-startup -P tools/build_concert.py"""
from math import sin, cos, pi, tau, exp
from pathlib import Path
import random
import bpy
from mathutils import Vector

ROOT = Path(__file__).resolve().parents[1]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.context.preferences.filepaths.save_version = 0
random.seed(70)
scene = bpy.context.scene
mats = {}


def pigment(name, color, metal=.25, shine=.3, glow=0):
    rgb = tuple((v/255)**2.2 for v in bytes.fromhex(color))
    m = mats[name] = bpy.data.materials.new(name)
    m.use_nodes = True
    p = m.node_tree.nodes.get('Principled BSDF').inputs
    p['Base Color'].default_value = m.diffuse_color = (*rgb, 1)
    p['Metallic'].default_value = metal
    p['Roughness'].default_value = shine
    if glow:
        p['Emission Color'].default_value = (*rgb, 1)
        p['Emission Strength'].default_value = glow


pigment('Enamel', '263462', .5)
pigment('Indigo', '101530', .18)
pigment('Brass', 'ffbf75', .66, .24, .13)
pigment('Pearl', 'fff1de', .42, .22)
pigment('Lagoon', '328ab8', .36)
pigment('Aqua', '53eeff', .1, .2, 1.4)
pigment('Stardust', 'ffdc95', .2, .2, 1.45)
pigment('Iris', 'a792ff', .1, .2, 1)
pigment('Bell', '74bafa', .06, .32, .48)
pigment('Mesh', '22213c', .32)
pigment('School', '307bb1', .15, .38, .18)

# Batch surfaces per moving part and material, keeping draw calls low in OBS.
surfaces = {}


def grid(mat, u, v, point, closed=True):
    verts, faces = surfaces.setdefault(mat, ([], []))
    offset = len(verts)
    stride = u if closed else u+1
    for j in range(v+1):
        for i in range(stride):
            verts.append(point(i*tau/u, j/v))
            if j and i < u:
                a = offset+(j-1)*stride+i
                b = offset+(j-1)*stride+(i+1)%stride
                faces.append((a, b, b+stride, a+stride))


def ellipse(mat, pos, scale, n=16):
    x, y, z = pos
    a, b, c = scale
    grid(mat, n, n//2, lambda t,h: (x+a*cos(t)*sin(h*pi), y+b*sin(t)*sin(h*pi), z-c*cos(h*pi)))


def pipe(mat, points, r, n=8):
    pts = list(map(Vector, points))
    axis = Vector((0,1,0))
    rings = []
    for i, p in enumerate(pts):
        normal = (pts[min(i+1,len(pts)-1)]-pts[max(0,i-1)]).normalized()
        if abs(normal.dot(axis)) > .999:
            axis = Vector((1,0,0))
        side = normal.cross(axis).normalized()
        axis = side.cross(normal)
        radius = r if isinstance(r,(int,float)) else r(i/(len(pts)-1))
        rings.append((p, axis*radius, side*radius))
    def at(t,h):
        p,a,b = rings[round(h*(len(pts)-1))]
        return p + a*cos(t) + b*sin(t)
    grid(mat, n, len(pts)-1, at)


def arc(mat, center, radius, r, first=0, last=tau, steps=128):
    x,y,z = center
    pts = [first+(last-first)*i/steps for i in range(steps+1)]
    pipe(mat, [(x+radius*cos(a),y,z+radius*sin(a)) for a in pts], r)


def star(mat, pos, size):
    x,y,z = pos
    grid(mat, 8, 4, lambda a,h: (x+size*.7*cos(a)**3*sin(h*pi),y-size*.24*cos(h*pi),z+size*sin(a)**3*sin(h*pi)))


def flush(name, pos=(0,0,0)):
    obj = bpy.data.objects.new(name, None)
    scene.collection.objects.link(obj)
    obj.location = pos
    for label,(verts,faces) in surfaces.items():
        mesh = bpy.data.meshes.new(name+'_'+label)
        mesh.from_pydata(verts, [], faces)
        mesh.materials.append(mats[label])
        if label in ('Nacre','Satin','Brass','Glass','Moon'):
            mats[label].use_backface_culling = False
        mesh.polygons.foreach_set('use_smooth',[True]*len(faces))
        mesh.update()
        part = bpy.data.objects.new(mesh.name,mesh)
        scene.collection.objects.link(part)
        part.parent = obj
    surfaces.clear()
    return obj


# Brass and porcelain observatory arch, with hanging constellation lamps.
for r,w,mat in [(7.42,.35,'Enamel'), (7.82,.05,'Brass'), (7.11,.085,'Brass'), (6.98,.018,'Aqua'),
                (7.27,.033,'Lagoon'),(7.58,.024,'Brass'),(7.95,.017,'Stardust')]:
    arc(mat,(0,0,2.95),r,w,-.45,pi+.45)
for i in range(59):
    a = pi*i/58
    x,z=7.42*cos(a),2.95+7.42*sin(a)
    star('Stardust' if i%4==0 else 'Brass',(x,-.36,z),.19 if i%4==0 else .07)
for s in [-1,1]:
    for x,z,k in [(6.62,4.33,.19),(6.18,5.28,.115),(5.88,5.94,.21),(5.28,6.91,.12),(4.82,7.21,.18),
                  (3.68,7.72,.11),(3.27,7.04,.22),(2.92,7.73,.09)]:
        pipe('Brass',[(x*s,-.04,z),(x*s,-.04,10)],.009)
        star('Stardust',(x*s,-.04,z),k)
        ellipse('Aqua',(x*s,-.04,z+.45),(.045,)*3,10)
    # Fluted side columns and curved console.
    for i in range(7):
        x=s*(7.15+i*.17)
        h=2.6+.24*i
        pipe('Enamel',[(x,-1,0),(x,-1,h)],.08)
        pipe('Aqua' if i%2 else 'Iris',[(x,-1,h-.82),(x,-1,h)],.045)
        ellipse('Brass',(x,-1,h),(.09,.09,.064))
for z,w,mat in [(0,.92,'Indigo'),(.68,.34,'Enamel'),(1,.056,'Brass'),(1.1,.022,'Aqua'),(.49,.022,'Iris')]:
    pipe(mat,[(i*.1,-.6,z+.009*(i*.1)**2) for i in range(-95,96)],w,18)
flush('Proscenium')

for r,w,mat in [(2.81,.016,'Stardust'),(2.95,.011,'Brass'),(3.19,.013,'Aqua')]:
    arc(mat,(0,0,0),r,w)
for i in range(96):
    a = tau*i/96
    r=3.05
    pipe('Brass',[(cos(a)*j,0,sin(a)*j) for j in (r, r+(.14 if i%4==0 else .05))],.012,5)
    if i%8==0:
        star('Stardust',(r*cos(a),-.03,r*sin(a)),.15)
flush('Orrery',(0,.5,4.43))

for i in range(56):
    x=(i-27.5)*.235
    pipe('Aqua' if i%3 else 'Iris',[(0,0,0),(0,0,1)],.047)
    ellipse('Pearl',(0,0,1),(.05,.03,.032),8)
    flush('Band%02d'%i,(x,-.48,1.08+.009*x*x))

for i,(x,y,z,scale) in enumerate([(-4.74,1,5.31,.98),(4.67,1,5.84,.79),(5.54,.8,4.32,.47),(-3.62,1,6.29,.36)]):
    def cap(a,t):
        r=cos(t*pi*.5)*(.94+.045*cos(12*a))
        return (r*cos(a),r*sin(a),.8*sin(t*pi*.5)+.06*cos(12*a)*(1-t))
    grid('Bell',96,16,cap)
    pipe('Aqua',[cap(j*tau/144,0) for j in range(145)],.025)
    for j in range(12):
        a=j*tau/12
        pipe('Iris' if j%2 else 'Aqua',[cap(a,k/16) for k in range(17)],.011,5)
        ellipse('Stardust',cap(a+.23,.23),(.042,)*3,8)
        h=random.uniform(1.1,2.4)
        r=random.uniform(.32,.79)
        pipe('Iris' if j%2 else 'Aqua',
             [(r*cos(a)+.17*sin(a+k*.4)+.24*k/32,r*sin(a)+.1*sin(k*.3),.1-h*k/32) for k in range(33)],
             lambda t:(.054 if j%3==0 else .017)*(1.03-t),6)
    jelly=flush('Medusa'+str(i),(x,y,z))
    jelly.scale=(scale,)*3
    jelly.rotation_euler[1]=-.28 if x<0 else .23

for i in range(2):
    for j in range(17):
        x,z=random.uniform(-2.3,2.3),random.uniform(-.64,.64)
        r=random.uniform(.08,.21)
        ellipse('School',(x,0,z),(r,.04,r*.37),10)
        pipe('School',[(x-r*.69,0,z),(x-r*1.48,0,z+.02)],lambda t:r*(.06+t*.35),6)
    flush('Shoal'+str(i),(-4+i*8,3,3.27+i*3.82))

# Two scallop-shell amphitheatres, pearl lamps and coral reefs.
pigment('Nacre', 'e1b9ff', .31, .24, .12)
pigment('Satin', '8f7ad9', .21, .28, .17)
pigment('Coral', 'ff7693', .13, .35, .22)
pigment('Reef', '222150', .16, .53)
pigment('Kelp', '14587e', .35, .25)
pigment('Turquoise', '28beda', .34, .22, .24)
pigment('Moon', 'ffdfba', .05, .22, .79)
pigment('Glass', 'aedfff', .12, .15, .13)
pigment('Silver', 'b9d9ff', .72, .32, .08)
pigment('Onyx', '0d1539', .35, .2)
pigment('Rose', '978bff', .09, .36, .19)
pigment('Petal', '67cafc', .08, .29, .19)
pigment('PetalEdge', 'd3f4ff', .27, .29, .22)

def tube(mat, path, r, steps=48, n=8):
    pipe(mat,[path(j/steps) for j in range(steps+1)],r,n)


def circle(mat,pos,r,w):
    x,y,z=pos
    tube(mat,lambda a:(x+r*cos(a*tau),y+r*sin(a*tau),z),w,64)


def branch(start, angle, length, diameter, depth):
    x,y,z=start
    def path(t):
        a=angle+.16*sin(5*t)
        return x+length*t*sin(a), y+.12*t, z+length*t*cos(a)
    tube('Coral',path,lambda u:diameter*(1-.62*u),9,7)
    if depth:
        for u,s in [(.5,1),(.82,-1),(.98,.37)]:
            branch(path(u),angle+s*random.uniform(.52,1.1),length*random.uniform(.45,.69),diameter*.63,depth-1)
    else:
        ellipse('Moon',path(1),(diameter*.74,)*3,8)


for s in [-1,1]:
    for j in range(28):
        x=random.uniform(3.1,8.6)*s
        size=.29+random.random()*.64
        ellipse('Reef' if j%3 else 'Enamel',(x,random.uniform(-2.1,-1.1),.72+.035*(abs(x)-3)**2),
                (size,size*.64,size*random.uniform(.5,1.7)),14)
    for j in range(23):
        x=random.uniform(3.1,8.4)*s
        length=random.uniform(.72,1.9)+max(0,abs(x)-6)*.57
        y=random.uniform(-2,-1)
        curve=random.uniform(-1,1)
        def leaf(t):
            return (x+curve*t*t+.15*sin(t*6),y-.2*t,1+t*length)
        tube('Kelp' if j%4 else 'Turquoise',leaf,lambda t:.018+.105*sin(t*pi),18)
        tube('Turquoise',lambda t:Vector(leaf(t))+Vector((0,-.11*sin(pi*t),0)),.011,18,5)
    for x,angle,scale,z in [(7.24,.22,1.19,2.1),(5.25,-.45,.82,1.64),(3.56,-.22,.55,1.36)]:
        branch((x*s,-2.33,z),angle*s,.78*scale,.083*scale,3)
    flush('ReefL' if s<0 else 'ReefR')
    # An open ribbed shell made of two nacre surfaces edged in brass.
    def shell(a,r):
        phi=(a/tau-.5)*2.6
        flute=cos(13*a)
        length=(1.6+.5*cos(phi)+.048*flute)*r
        return (s*(6.19+length*sin(phi)+.21*r), -2.59+.54*r-.64*r*r+.092*flute*r,
                1.53+length*cos(phi)*.91-.09*r)
    grid('Nacre',208,12,shell,False)
    grid('Satin',208,10,lambda a,r:(shell(a,r)[0],shell(a,r)[1]+.11,shell(a,r)[2]),False)
    tube('Brass',lambda u:shell(u*tau,1),.037,208)
    for j in range(14):
        tube('Pearl',lambda r:shell(j*tau/13,r),.026,19)
    for j in range(13):
        tube('Brass',lambda r:shell((j+.5)*tau/13,r),.012,14,5)
        ellipse('Stardust',shell((j+.5)*tau/13,.914),(.034,)*3,8)
    # Tiered lamp base, gilded scallop lip and a luminous pearl.
    for r,z,mat in [(1.32,1.5,'Indigo'),(1.25,1.58,'Brass'),(1.04,1.66,'Enamel'),(.85,1.78,'Brass')]:
        ellipse(mat,(s*6.19,-2.9,z),(r,.77*r,.28),32)
    for i in range(3):
        tube('Aqua' if i==1 else 'Brass',lambda t:(s*(6.19+1.18*cos(t*pi)),-2.92-.85*sin(pi*t),1.84-.28*sin(pi*t)-.087*i),.028,36)
    ellipse('Moon',(s*6.19,-3.04,2.36),(.515,)*3,40)
    for j in range(17):
        a=j*pi/16
        ellipse('Pearl',(s*(6.19+.83*cos(a)),-3.04-.71*sin(a),1.965-.09*sin(a)),(.086,)*3,12)
    flush('ScallopL' if s<0 else 'ScallopR')
    # Multiple flutes of curling metal like a wave breaking into sea foam.
    for j in range(5):
        def scroll(t):
            a=t*7.35-.34
            r=2.42*exp(-2.64*t)+j*.136*(1-t)
            return (s*(7.43+r*sin(a)), -3.46+.25*sin(a)+j*.024, 4.23-r*cos(a))
        tube('Brass' if j in (0,4) else 'Lagoon',scroll,lambda t:(.076 if j<4 else .037)*(1-.7*t),84)
    for j in range(18):
        a=-.5+j*.132
        ellipse('Stardust',(s*(7.3+.76*cos(a)),-3.9,4.28+.72*sin(a)),(.04,)*3,10)
    for j in range(5):
        def bow(t):
            return s*(8.32-4.87*t),-1.27+.09*j,5.87+.6*t+2.94*t*t+.16*j+.32*sin(4.8*t)
        tube('Brass' if j in (0,4) else 'Enamel',bow,.086 if j!=4 else .038)
    for j in range(28):
        x,y,z=bow(j/28)
        ellipse('Moon',(x,y-.22,z-.21),(.055,)*3,10)
    # Secondary draped pearl chains.
    for n in range(2):
        def chain(t):
            return s*(4.36+t*3.73),-1.52-.05*n,8.71-1.33*t-(.59+.32*n)*sin(pi*t)
        tube('Brass',chain,.016)
        for j in range(26):
            ellipse('Pearl',chain(j/26),(.036 if j%4 else .071,)*3,10)
    flush('FiligreeL' if s<0 else 'FiligreeR')
    # Flared stage monitors with inset woofers and knurled trim.
    for r,depth,mat in [(.79,0,'Indigo'),(.72,.05,'Enamel'),(.63,.1,'Brass'),(.6,.14,'Onyx'),
                        (.51,.16,'Reef'),(.42,.18,'Indigo'),(.18,.22,'Lagoon')]:
        ellipse(mat,(0,-depth,0),(r,.22,r),32)
    for r,depth,mat,w in [(.73,.155,'Brass',.026),(.635,.231,'Aqua',.021),(.5,.29,'Enamel',.043),
                          (.44,.301,'Kelp',.015),(.2,.388,'Brass',.024)]:
        arc(mat,(0,-depth,0),r,w,steps=64)
    star('Stardust',(0,-.46,0),.122)
    for j in range(14):
        a=j*tau/14
        ellipse('Pearl',(.686*sin(a),-.188,.686*cos(a)),(.027,)*3,8)
    monitor=flush('MonitorL' if s<0 else 'MonitorR',(4.1*s,-3.7,1.73))
    monitor.rotation_euler[2]=-s*.37
    # Folded sea roses and scattered beadwork on the front of the stage.
    for j in range(26):
        x=random.uniform(2.65,8.6)*s
        z=.31+.58*abs(sin(x*2.35))+.26*random.random()
        r=random.uniform(.022,.104)
        ellipse('Pearl' if j%4 else 'Stardust',(x,-4.4,z),(r,)*3,12)
    for x,z,r in [(7.96,1.16,.68),(7.19,.73,.54),(5.05,.43,.34),(4.62,.66,.39),
                  (3.68,.84,.42),(3.19,1.18,.32),(2.84,.79,.27)]:
        x*=s
        for k in range(19):
            angle=2.4*k
            width=.64 if k>10 else .96
            def petal(a,h):
                u=(a/pi-1)
                phi=angle+width*u+h*.3
                radius=r*(.028*k+h*(.21+.021*k))*(1-.31*u*u)
                fold=r*(.48-.35*u*u+.34*sin(h*2.7)+.024*cos(4*phi)-.028*k)
                return (x+radius*cos(phi),-4.49-fold,z+radius*sin(phi))
            grid('Rose' if k%3 else 'Petal',10,5,petal,False)
            tube('PetalEdge',lambda u:petal(u*tau,1),.009*r,10,4)
        ellipse('Stardust',(x,-4.49-.7*r,z),(.14*r,)*3,10)
        for k in range(4):
            a=random.uniform(-1.4,1.4)
            tube('Turquoise' if k%2 else 'Kelp',lambda t:(x+1.55*r*sin(a)*t,-4.18,
                 z+1.53*r*cos(a)*t),lambda u:.004+r*.24*sin(pi*u),14)
    flush('FoamL' if s<0 else 'FoamR')
    for j in range(28):
        r=random.uniform(.026,.114)
        ellipse('Glass',(s*random.uniform(2.6,7.9),random.uniform(-2.9,-1.24),random.uniform(1.95,8.4)),(r,)*3,16)
    flush('BubblesL' if s<0 else 'BubblesR')

# Handheld wireless vocal microphone. Origin = centre of the grip.
def lathe(mat,profile):
    def vertex(a,t):
        z,r=profile[round(t*(len(profile)-1))]
        return r*cos(a),r*sin(a),z
    grid(mat,48,len(profile)-1,vertex)


lathe('Onyx',[(-.76,.001),(-.75,.079),(-.71,.105),(.48,.125),(.54,.146),(.64,.161)])
for z,r,h,mat in [(-.691,.109,.042,'Brass'),(-.633,.108,.016,'Aqua'),(.36,.129,.025,'Brass'),
                  (.417,.129,.036,'Lagoon'),(.47,.136,.043,'Brass'),(.57,.18,.035,'Aqua'),(.62,.195,.047,'Brass')]:
    lathe(mat,[(z,r-.012),(z+.005,r),(z+h,r),(z+h+.004,r-.012)])
for j in range(13):
    circle('Lagoon',(0,0,-.619+.018*j),.107,.004)
star('Stardust',(0,-.126,.293),.061)
ellipse('Mesh',(0,0,.85),(.255,.255,.296),40)
for side in [-1,1]:
    for j in range(28):
        def wire(t):
            a=t*2.98-1.49
            c=side*t*2.85+j*tau/28
            return (.256*cos(a)*cos(c),.256*cos(a)*sin(c),.85+.297*sin(a))
        tube('Silver',wire,.0062,36,4)
circle('Brass',(0,0,.85),.26,.024)
circle('Enamel',(0,0,.891),.254,.014)
circle('Aqua',(0,0,.802),.254,.009)
mic=flush('VocalMic',(.57,-4,4.52))
mic.rotation_euler[1]=-.32

bpy.ops.object.camera_add(location=(0,-18,4.5),rotation=(pi/2,0,0))
scene.camera=bpy.context.object
scene.camera.data.type='ORTHO'
scene.camera.data.ortho_scale=16
scene.render.resolution_x=1920
scene.render.resolution_y=1080
for x,color in [(-4,(.64,.89,1)),(5,(1,.59,.36))]:
    bpy.ops.object.light_add(type='AREA',location=(x,-6,8))
    light=bpy.context.object
    light.rotation_euler=(Vector((0,0,4))-light.location).to_track_quat('-Z','Y').to_euler()
    light.data.energy,light.data.size,light.data.color=1100,6,color
scene.world=bpy.data.worlds.new('Midnight')
scene.world.color=(.018,.088,.21)
for area in bpy.context.screen.areas:
    if area.type=='VIEW_3D':
        view=area.spaces.active
        view.region_3d.view_perspective='CAMERA'
        view.overlay.show_overlays=False
        view.shading.color_type='MATERIAL'
        view.shading.show_cavity=True
        view.shading.show_specular_highlight=True
bpy.ops.wm.save_as_mainfile(filepath=str(ROOT/'art/concert/Tide.blend'), compress=True)
bpy.ops.export_scene.gltf(filepath=str(ROOT/'web/concert/tide.glb'), export_format='GLB')
