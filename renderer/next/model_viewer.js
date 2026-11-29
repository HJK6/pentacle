// A standalone bundle, loaded by Forge and the model picture recorder.
import {
  AmbientLight, Box3, BufferGeometry, Color, DirectionalLight, DoubleSide, EdgesGeometry, Float32BufferAttribute,
  GridHelper, Group, LineBasicMaterial, LineSegments, Mesh, MeshStandardMaterial,
  Matrix4, OrthographicCamera, PerspectiveCamera, Quaternion, Raycaster, Scene, Vector2, Vector3, WebGLRenderer,
} from 'three';
import { makeMeshReader } from '../../lib/model_mesh.cjs';

const readMesh = makeMeshReader({ Matrix4, Vector3, Quaternion, Box3 });

const rad = Math.PI / 180;
const STROKE = [130, 130, 130];
const STROKE_RADIUS = 2;
const COVERAGE_ALPHA = 32;
const STROKE_TOLERANCE = 3;

export function openModelViewer(canvas, { up, view, bytes, picture = false, theme, onDraw, onPick }) {
  let renderer;
  try { renderer = new WebGLRenderer({ canvas, alpha:true, antialias:true, preserveDrawingBuffer:picture }); }
  catch { throw new Error('Model viewer needs WebGL 2'); }
  try {
    renderer.setPixelRatio(1);
    let width = canvas.width, height = canvas.height, aspect = width / height;
    renderer.setSize(width,height,false);
    renderer.setClearAlpha(0);
    const scene = new Scene();
    const camera = new OrthographicCamera();
    const stage = new Group(), content = new Group();
    // Convert model coordinates to a Y-up staging space. +X is screen-right
    // at zero turn, and model-front maps to world +Z under both up conventions.
    if (up === 'z') content.rotation.x = -Math.PI/2;
    scene.add(stage);
    stage.add(content);
    const { geometry } = readMesh(new Uint8Array(bytes));
    const byName = new Map(geometry.map(m => [m.name,m]));
    const groups = new Map();
    const pickTargets = [];
    const owned = new Set();
    const make = resource => { owned.add(resource); return resource; };
    const thin = make(new LineBasicMaterial({ color:new Color(0x252a30), transparent:true, opacity:0.36 }));
    const highlight = make(new LineBasicMaterial({color:new Color(0x38bdf8),depthTest:false}));
    for (const part of view.parts) {
      const copies = [];
      const material = make(new MeshStandardMaterial({ color:new Color(part.color), roughness:1, metalness:0, side:DoubleSide }));
      for (const [copy, name] of part.nodes.entries()) {
        const data = byName.get(name);
        const frame = new Group(), placement = new Group();
        placement.matrixAutoUpdate = false;
        placement.matrix.fromArray(data.matrix);
        frame.add(placement); content.add(frame);
        const outlines = [];
        for (const positions of data.primitives) {
          const g = make(new BufferGeometry());
          g.setAttribute('position',new Float32BufferAttribute(positions,3));
          g.computeVertexNormals();
          g.computeBoundingBox();
          const mesh = new Mesh(g,material);
          if (!picture) pickTargets.push({ mesh, frame, id: part.id, copy });
          const edges = make(new EdgesGeometry(g,28));
          if (!picture) mesh.add(new LineSegments(edges,thin));
          const outline = new LineSegments(edges,highlight);
          outline.visible = false; outline.renderOrder = 2;
          if (!picture) mesh.add(outline);
          outlines.push(outline);
          placement.add(mesh);
        }
        copies.push({ frame, outlines });
      }
      groups.set(part.id,{part,copies});
    }
    scene.add(new AmbientLight(0xffffff,1.9));
    const sun = new DirectionalLight(0xffffff,2);
    sun.position.set(3,5,4); scene.add(sun);
    const assembled = new Box3().setFromObject(content,true);
    const center = assembled.getCenter(new Vector3());
    const radius = Math.max(assembled.getSize(new Vector3()).length()/2,0.001);
    const step = Number((radius / 4).toPrecision(2));
    let grid;
    if (!picture) {
      grid = new GridHelper(16*step,16,0x57616a,0x39434b);
      grid.position.set(center.x,assembled.min.y-radius*0.005,center.z);
      stage.add(grid); make(grid);
    }
    const target = center.clone();
    let sceneBounds = assembled;
    const gridColors = new Color();
    function applyTheme(colors) {
      if (!colors || picture) return;
      renderer.setClearColor(colors.background, 1);
      thin.color.set(colors.edge);
      highlight.color.set(colors.outline);
      gridColors.set(colors.grid);
      const attribute = grid.geometry.getAttribute('color');
      for (let i = 0; i < attribute.count; i++) attribute.setXYZ(i, gridColors.r, gridColors.g, gridColors.b);
      attribute.needsUpdate = true;
    }
    applyTheme(theme);
    let turn = view.camera?.turn ?? -35, tilt = view.camera?.tilt ?? 25, zoom = 1;
    const focus = new Vector3();
    let xrSession, disposed = false;
    const rays = new Raycaster();
    function render() {
      if (renderer.xr.isPresenting) return;
      const t = turn*rad, e = tilt*rad;
      const visibleBounds = sceneBounds;
      const span = visibleBounds.getSize(new Vector3()).length();
      camera.position.set(Math.sin(t)*Math.cos(e),Math.sin(e),Math.cos(t)*Math.cos(e))
        .multiplyScalar(Math.max(radius,span/2)*4).add(target);
      camera.lookAt(target);
      const half = radius*1.15*Math.max(1,1/aspect)/zoom;
      camera.left=-half*aspect; camera.right=half*aspect; camera.top=half; camera.bottom=-half;
      const depth = visibleBounds.getCenter(focus).distanceTo(camera.position) + span;
      camera.near = 0; camera.far = Math.max(radius*10,depth*2); camera.updateProjectionMatrix();
      renderer.render(scene,camera);
      onDraw?.();
    }
    function partBox(id, copy) {
      const group = groups.get(id);
      if (!group) return null;
      const projection = new Box3(), point = new Vector3();
      const copies = copy === undefined ? group.copies : group.copies.slice(copy, copy + 1);
      for (const { frame } of copies) {
        if (!frame.visible) continue;
        frame.traverse(obj => {
          if (!obj.isMesh) return;
          const vertices = obj.geometry.getAttribute('position');
          const matrix = new Matrix4().multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse).multiply(obj.matrixWorld);
          for (let i = 0; i < vertices.count; i++) projection.expandByPoint(point.fromBufferAttribute(vertices,i).applyMatrix4(matrix));
        });
      }
      if (projection.isEmpty()) return null;
      return {
        id, left: (1+projection.min.x)*width/2, right: (1+projection.max.x)*width/2,
        top: (1-projection.max.y)*height/2, bottom: (1-projection.min.y)*height/2,
      };
    }

    function pick(x,y) {
      const targets = pickTargets.filter(({ frame }) => frame.visible);
      rays.setFromCamera(new Vector2(x/width*2-1,1-y/height*2),camera);
      const [hit] = rays.intersectObjects(targets.map(target => target.mesh),false);
      if (!hit) return null;
      const { id, copy } = targets.find(target => target.mesh === hit.object);
      return { id, copy };
    }

    function endXR() {
      renderer.setAnimationLoop(null);
      renderer.xr.enabled = false;
      stage.scale.setScalar(1);
      stage.position.set(0,0,0);
      xrSession = null;
      if (!disposed) render();
    }

    async function enterXR(xr) {
      if (xrSession || disposed) return;
      const session = await xr.requestSession('immersive-vr');
      if (xrSession || disposed) { await session.end(); return; }
      xrSession = session;
      session.addEventListener('end', endXR, { once: true });
      renderer.xr.enabled = true;
      renderer.xr.setReferenceSpaceType('local');
      const camera = new PerspectiveCamera(60,1,0.01,100);
      // Library coordinates are millimetres, WebXR coordinates are metres.
      stage.scale.setScalar(0.001);
      stage.position.copy(center).multiplyScalar(-0.001);
      stage.position.z -= Math.max(0.6, radius * 0.002);
      try {
        await renderer.xr.setSession(session);
        if (!disposed) renderer.setAnimationLoop(() => renderer.render(scene,camera));
      } catch (error) {
        if (xrSession === session) await session.end().catch(endXR);
        throw error;
      }
    }

    const pointers = new Map();
    let tap = null;
    function orbit(dx,dy) { turn+=dx; tilt=Math.max(-89,Math.min(89,tilt+dy)); render(); }
    function shift(dx,dy) {
      target.addScaledVector(new Vector3().setFromMatrixColumn(camera.matrixWorld,0),-dx*(camera.right-camera.left)/width);
      target.addScaledVector(new Vector3().setFromMatrixColumn(camera.matrixWorld,1),dy*(camera.top-camera.bottom)/height);
    }
    function slide(dx,dy) { shift(dx,dy); render(); }

    function magnify(factor, x = width/2, y = height/2) {
      if (!(Number.isFinite(factor) && factor > 0)) return;
      const previous = zoom;
      zoom = Math.min(10,Math.max(0.1,zoom*factor));
      shift((width/2-x)*(1-previous/zoom), (height/2-y)*(1-previous/zoom));
      render();
    }

    const midpoint = ([a,b]) => [(a.x+b.x)/2, (a.y+b.y)/2];
    const distance = ([a,b]) => Math.hypot(a.x-b.x,a.y-b.y);
    const point = event => {
      const rect = canvas.getBoundingClientRect();
      return { x: event.clientX-rect.left, y: event.clientY-rect.top };
    };
    const drag = event => {
      const id = event.pointerId;
      const at = point(event);
      if (event.type === 'pointerdown') {
        tap = pointers.size === 0 && event.button === 0 && !event.shiftKey ? { id, ...at } : null;
        pointers.set(id, at);
        canvas.setPointerCapture(id);
        return;
      }
      if (!pointers.has(id)) return;
      if (event.type !== 'pointermove') {
        pointers.delete(id);
        if (tap?.id === id && event.type === 'pointerup' && Math.hypot(at.x-tap.x,at.y-tap.y) < 5) onPick?.(pick(at.x,at.y));
        tap = null;
        return;
      }
      if (tap?.id === id && Math.hypot(at.x-tap.x,at.y-tap.y) >= 5) tap = null;
      const before = pointers.size >= 2 ? [...pointers.values()] : null;
      const previous = pointers.get(id);
      pointers.set(id, at);
      if (event.pointerType === 'touch' && before) {
        const after = [...pointers.values()];
        const [x0,y0] = midpoint(before), [x,y] = midpoint(after);
        shift(x-x0,y-y0);
        magnify(distance(after) / Math.max(distance(before), 1),x,y);
      } else {
        const dx = at.x-previous.x, dy = at.y-previous.y;
        if (event.shiftKey || (event.buttons & 2)) slide(dx,dy);
        else orbit(dx/3,dy/3);
      }
    };
    const wheel = event=>{
      event.preventDefault();
      const { x, y } = point(event);
      magnify(Math.exp(-event.deltaY*0.002),x,y);
    };
    const menu = e=>e.preventDefault();
    const drags = ['pointerdown','pointermove','pointerup','pointercancel','lostpointercapture'];
    if (!picture) {
      drags.forEach(e=>canvas.addEventListener(e,drag));
      canvas.addEventListener('wheel',wheel,{passive:false});
      canvas.addEventListener('contextmenu',menu);
    }
    function measureVisible() {
      content.updateMatrixWorld(true);
      sceneBounds = new Box3();
      const world = new Box3();
      for (const { copies } of groups.values()) for (const { frame } of copies) {
        if (frame.visible) frame.traverse(mesh => {
          if (mesh.isMesh) sceneBounds.union(world.copy(mesh.geometry.boundingBox).applyMatrix4(mesh.matrixWorld));
        });
      }
    }
    render();
    return {
      render, orbit, slide, zoom:magnify, pick, projectedPartBox:partBox, enterXR,
      projectedPartBoxes: () => [...groups.keys()].map(id => partBox(id)).filter(Boolean),
      gridStep: step,
      resize(w,h) {
        if (w < 1 || h < 1 || (width === w && height === h)) return;
        width = w; height = h; aspect = w/h;
        renderer.setSize(w,h,false);
        render();
      },
      snapshot() { return { turn, tilt, zoom, target: target.toArray() }; },
      restore(snapshot) {
        ({ turn, tilt, zoom } = snapshot);
        target.fromArray(snapshot.target);
        render();
      },
      setTheme(colors) { applyTheme(colors); render(); },
      fit() {
        if (sceneBounds.isEmpty()) return;
        sceneBounds.getCenter(target);
        zoom = radius / Math.max(radius*0.03,sceneBounds.getSize(new Vector3()).length()/2);
        render();
      },
      explode(amount) {
        if (!Number.isFinite(amount)) return;
        for (const {part,copies} of groups.values()) for (const {frame} of copies) {
          frame.position.fromArray(part.explode ?? [0,0,0]).multiplyScalar(Math.max(0,Math.min(amount,1)));
        }
        measureVisible();
        render();
      },
      select(id, copy) {
        for (const [key,{copies}] of groups) copies.forEach(({outlines}, i) => {
          for (const outline of outlines) outline.visible = key === id && (copy === undefined || copy === i);
        });
        render();
      },
      hideParts(ids) {
        for (const [id,{copies}] of groups) for (const {frame} of copies) frame.visible = !ids.has(id);
        measureVisible();
        render();
      },
      dispose() {
        disposed = true;
        if (xrSession) {
          const session = xrSession;
          session.removeEventListener('end',endXR);
          endXR();
          void session.end().catch(() => {});
        }
        drags.forEach(e=>canvas.removeEventListener(e,drag));
        canvas.removeEventListener('wheel',wheel); canvas.removeEventListener('contextmenu',menu);
        for (const res of owned) res.dispose();
        renderer.dispose(); renderer.forceContextLoss();
      },
    };
  } catch (error) {
    renderer.dispose(); renderer.forceContextLoss();
    throw error;
  }
}

function coverage(raw) {
  return Uint8Array.from({length:raw.length/4},(_,i)=>Number(raw[i*4+3]>=COVERAGE_ALPHA));
}

function boundary(mask,w,h) {
  const expected = new Uint8Array(w*h);
  for (let y=0;y<h;y++) for (let x=0;x<w;x++) {
    const i=y*w+x;
    if (mask[i]) continue;
    for (let dy=-STROKE_RADIUS;dy<=STROKE_RADIUS;dy++) for (let dx=-STROKE_RADIUS;dx<=STROKE_RADIUS;dx++) {
      if (dx*dx+dy*dy<=STROKE_RADIUS**2 && x+dx>=0 && x+dx<w && y+dy>=0 && y+dy<h && mask[(y+dy)*w+x+dx]) {
        expected[i]=1;
      }
    }
  }
  return expected;
}

const luminance = rgb=>rgb.reduce((sum,v,i)=>{
  const c=v/255;
  return sum+[0.2126,0.7152,0.0722][i]*(c<=0.04045 ? c/12.92 : ((c+0.055)/1.055)**2.4);
},0);

export function assessPicture(raw, captured, w, h, wells) {
  const mask=coverage(raw), ring=boundary(mask,w,h);
  const expected=ring.reduce((a,b)=>a+b,0);
  if (!expected) throw new Error('Model picture is blank or lacks a visible exterior');
  const passed=wells.map(()=>0);
  let matched=0;
  for (let i=0;i<ring.length;i++) if (ring[i]) {
    const [r,g,b,a]=captured.subarray(i*4,i*4+4);
    if (a && [r,g,b].every((v,j)=>Math.abs(v-STROKE[j])<=STROKE_TOLERANCE)) {
      matched++;
      wells.forEach((well,j)=>{
        const foreground=luminance([r,g,b].map((v,k)=>v*a/255+well[k]*(1-a/255)));
        const background=luminance(well);
        if ((Math.max(foreground,background)+0.05)/(Math.min(foreground,background)+0.05)>=1.5) passed[j]++;
      });
    }
  }
  if (matched!==expected || passed.some(n=>n/expected<0.9)) throw new Error('Model picture needs the complete two-pixel exterior silhouette and contrast on all wells');
  return {expected,matched,contrast:passed.map(n=>n/expected)};
}

export async function makeModelPicture({bytes,view,up}, wells) {
  const w=448,h=280;
  const canvas = Object.assign(document.createElement('canvas'),{width:w,height:h});
  const stage = Object.assign(document.createElement('canvas'),{width:w,height:h});
  const ctx=stage.getContext('2d',{willReadFrequently:true});
  const renderer=openModelViewer(canvas,{bytes,view,up,picture:true});
  try {
    ctx.drawImage(canvas,0,0);
    const raw=ctx.getImageData(0,0,w,h);
    const ring=boundary(coverage(raw.data),w,h);
    const stroked=new ImageData(new Uint8ClampedArray(raw.data),w,h);
    for (let i=0;i<ring.length;i++) if (ring[i]) stroked.data.set([...STROKE,255],i*4);
    ctx.putImageData(stroked,0,0);
    const png=stage.toDataURL('image/png');
    const image=new Image();
    image.src=png; await image.decode();
    ctx.clearRect(0,0,w,h); ctx.drawImage(image,0,0);
    const measured=assessPicture(raw.data,ctx.getImageData(0,0,w,h).data,w,h,wells);
    return {png, measured, mask:raw.data};
  } finally { renderer.dispose(); }
}
