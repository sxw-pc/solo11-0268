from . import request,capacity,runtime
MODULES={'request':request,'capacity':capacity,'runtime':runtime}

from . import bankresize, slab
MODULES.update(bankresize=bankresize, slab=slab)
